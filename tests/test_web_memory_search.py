"""Exercise Workspace → Memory in Chromium against a disposable Horizon app."""
import socket
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from horizon.api import create_app


@pytest.fixture
def memory_site(tmp_path):
    app = create_app(tmp_path / "state" / "demo.sqlite3", tmp_path / "workspace",
                     registry=object(), runtime=object())
    app.state.store.add_memory("The sample binder is orange.", scope="user")
    app.state.store.add_memory("The sample notebook is blue.", scope="user")
    app.state.store.add_suggestion("improvement", "Organize the sample notebooks.")
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive()


@pytest.fixture(params=[(1200, 900), (390, 844)], ids=["desktop", "phone-width"])
def memory_page(memory_site, request):
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("needs Playwright Chromium")
        with playwright.chromium.launch() as browser:
            width, height = request.param
            page = browser.new_page(viewport={"width": width, "height": height},
                                    is_mobile=width < 760, has_touch=width < 760,
                                    service_workers="block")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(memory_site + "/")
                       else route.abort())
            page.goto(memory_site)
            if width < 760:
                page.get_by_role("button", name="Show context panel").click()
            page.get_by_role("tab", name="Memory").click()
            expect(page.get_by_text("The sample binder is orange.")).to_be_visible()
            yield page
            assert not errors, errors


def test_search_updates_only_history_and_keeps_the_editors_usable(memory_page):
    page = memory_page
    search = page.get_by_role("searchbox", name="Search memory history")
    editor = page.get_by_role("textbox", name="MEMORY.md", exact=True)
    requests = []
    held = []
    page.on("request", lambda request: requests.append(urlsplit(request.url).path))
    page.route("**/api/memories?q=binder", lambda route: held.append(route))
    editor.fill("My unsaved sample note.")
    search.fill("binder")
    with page.expect_request("**/api/memories?q=binder"):
        search.press("Enter")
    # Hold only the history request so the mid-search assertions do not depend on timing.
    page.wait_for_function("() => document.body.innerText.includes('memory…')")
    controls_during_search = search.is_visible(), editor.is_visible()
    assert len(held) == 1
    held.pop().continue_()
    expect(page.get_by_text("The sample binder is orange.")).to_be_visible()
    expect(page.get_by_text("The sample notebook is blue.")).to_have_count(0)
    expect(editor).to_have_value("My unsaved sample note.")
    expect(search).to_be_focused()
    search_requests = [path for path in requests if path in {"/api/memories", "/api/repositories", "/api/suggestions"}
                       or path.startswith("/api/memory/documents/")]
    assert (controls_during_search, search_requests) == ((True, True), ["/api/memories"]), search_requests


def test_failed_history_search_can_be_retried_without_leaving_memory(memory_page):
    page = memory_page
    search = page.get_by_role("searchbox", name="Search memory history")
    search_url = "**/api/memories?q=notebook"
    page.route(search_url, lambda route: route.fulfill(status=503, json={"detail": "Try again"}))
    search.fill("notebook")
    search.press("Enter")
    expect(page.get_by_text("Try again", exact=False)).to_be_visible()
    expect(search).to_have_value("notebook")
    expect(page.get_by_role("textbox", name="USER.md", exact=True)).to_be_visible()

    page.unroute(search_url)
    search.press("Enter")
    expect(page.get_by_text("The sample notebook is blue.")).to_be_visible()
    expect(page.get_by_text("The sample binder is orange.")).to_have_count(0)
    expect(page.get_by_text("Try again", exact=False)).to_have_count(0)


def test_late_search_response_does_not_replace_newer_results(memory_page):
    page = memory_page
    search = page.get_by_role("searchbox", name="Search memory history")
    older = "**/api/memories?q=binder"
    held = []
    page.route(older, lambda route: held.append(route))
    search.fill("binder")
    with page.expect_request(older):
        search.press("Enter")
    expect(page.get_by_text("Searching memory…")).to_be_visible()

    search.fill("notebook")
    search.press("Enter")
    expect(page.get_by_text("The sample notebook is blue.")).to_be_visible()
    with page.expect_request_finished(lambda request: request.url.endswith("?q=binder")):
        held.pop().continue_()
    # Let the browser consume the old response body and paint before checking the winner.
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    expect(page.get_by_text("The sample notebook is blue.")).to_be_visible()
    expect(page.get_by_text("The sample binder is orange.")).to_have_count(0)


def test_suggestion_dismissal_does_not_reopen_stale_controls_during_memory_reload(memory_page):
    page = memory_page
    dismiss = "**/api/suggestions/*/dismiss"
    docs = "**/api/memory/documents/MEMORY.md"
    dismiss_held, docs_held = [], []
    page.route(dismiss, lambda route: dismiss_held.append(route))
    with page.expect_request(dismiss):
        page.get_by_role("button", name="Dismiss", exact=True).click()

    page.get_by_role("tab", name="Tasks").click()
    page.route(docs, lambda route: docs_held.append(route))
    with page.expect_request(docs):
        page.get_by_role("tab", name="Memory").click()
    loading = page.get_by_text("Loading memory…", exact=True)
    expect(loading).to_be_visible()
    with page.expect_request_finished(lambda request: request.url.endswith("/dismiss")):
        dismiss_held.pop().continue_()
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")

    search = page.get_by_role("searchbox", name="Search memory history")
    assert loading.is_visible() and not search.is_visible()
    docs_held.pop().continue_()
    expect(search).to_be_visible()
