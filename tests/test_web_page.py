"""The page's own code, run with Node when it is installed."""
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="needs Node")


def render(*texts):
    done = subprocess.run(["node", str(Path(__file__).parent / "web/markdown.mjs")], input=json.dumps(texts),
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("text, html", [
    ("Plain, 2 * 3 * 4 and snake_case_name\nsecond line", "<p>Plain, 2 * 3 * 4 and snake_case_name\nsecond line</p>"),
    ("**a *b* c** ~~d~~ `x**y**` \\*e\\*", "<p><strong>a <em>b</em> c</strong> <del>d</del> <code>x**y**</code> *e*</p>"),
    ("***both*** and ``a`b``", "<p><strong><em>both</em></strong> and <code>a`b</code></p>"),
    ("## Title ##\ntext\n---", "<h4>Title</h4><p>text</p><hr></hr>"),
    ("> a\n> - b", '<blockquote><p>a</p><ul><li><p>b</p></li></ul></blockquote>'),
])
def test_text_marks(text, html):
    assert render(text) == [html]


def test_lists_keep_their_numbers_and_what_belongs_to_an_item():
    html, split, dates = render("1. one\n   - deep\n\n   more\n2. two\n\n```py\n- no\n```\n3. three", "- a\n- b\n\n- c\n1. d",
                                "It was in\n1986. A good year.")
    assert html.startswith('<ol start="1"><li><p>one</p><ul><li><p>deep</p></li></ul><p>more</p></li><li><p>two</p></li></ol>')
    assert "<code>- no</code>" in html and html.endswith('<ol start="3"><li><p>three</p></li></ol>')
    assert split == '<ul><li><p>a</p></li><li><p>b</p></li><li><p>c</p></li></ul><ol start="1"><li><p>d</p></li></ol>'
    assert "1986" in dates


def test_tasks_and_tables():
    tasks, table, pipes = render("- [x] done\n- [ ] open", "| A | B |\n|---|---:|\n| `x\\|y` | 1<br>2 |\n| only |\n\nafter", "a | b\nno table")
    assert tasks.count("checked") == 1 and tasks.count("disabled") == 2
    assert "<th>A</th>" in table and '<td class="is-right">1<br></br>2</td>' in table and "<code>x|y</code>" in table
    assert '<td>only</td><td class="is-right"></td>' in table and table.endswith("<p>after</p>")
    assert pipes == "<p>a | b\nno table</p>"


def test_code_blocks_keep_every_character():
    fenced, unfinished = render("```html\n<b>**x**</b>\n\n    y\n```", "~~~\nstill coming")
    assert "&lt;b&gt;**x**&lt;/b&gt;\n\n    y</code>" in fenced and "<span>html</span>" in fenced
    assert "<code>still coming</code>" in unfinished


def test_only_web_and_mail_links_open_and_html_stays_text():
    html, bad, bare = render("[docs](https://example.com/a_b_c_(d)) <img src=x onerror=alert(1)>", "[x](javascript:alert(1)) [f](notes.md)",
                             "see https://example.com/x_y_z. (https://example.com)")
    assert 'href="https://example.com/a_b_c_(d)"' in html and "<img" not in html and "&lt;img" in html
    assert "href" not in bad and ">f</span>" in bad
    assert 'href="https://example.com/x_y_z"' in bare and 'href="https://example.com"' in bare


def test_odd_texts_stay_quick():
    started = time.monotonic()
    render("*a " * 20_000, "[" * 20_000, "> " * 20_000, "- a\n\n" * 5_000, "\n" * 50_000, "`" * 20_000, "|-" * 20_000 + "\n" + "|-" * 20_000,
           "- x" + "\n" * 20_000 + "  y", "https://" * 5_000, "**a" * 10_000)
    assert time.monotonic() - started < 20
