"""The Usage window, and the red dot that marks machine translations."""
import io
import json
import re

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from test_core import TODAY, close_pool, fresh  # noqa: F401  (fixtures)

from app import db, export, web

DOT = '<span class="mt" role="img" title="Machine translated"></span>'
PAGES = ("/", "/weekly", "/sources", "/keywords", "/categories", "/runs")


@pytest.fixture()
def site(fresh):  # noqa: F811
    with TestClient(web.app) as c:
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        yield c


def story(key, title, title_en=None, body="", body_en=None, sid=None):
    sid = sid or db.one("INSERT INTO stories (status, category, published_on) VALUES ('relevant', 'military', %s) RETURNING id", (TODAY,))["id"]
    source = db.one("SELECT id FROM sources LIMIT 1")["id"]
    db.q("""INSERT INTO articles (story_id, source_id, url, title, body, lang, published_on, text_hash, keyword_ids, title_en, body_en, translated_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, '{}', %s, %s, 'M')""",
         (sid, source, f"https://e.cn/{key}", title, body, "zh" if title_en else "en", TODAY, key, title_en, body_en))
    return sid


def visible(page):
    """The words on the page, without the tags and their attributes."""
    return re.sub(r"<[^>]*>", " ", page)


def test_usage_window_is_on_every_page(site):
    sid = story("1", "PLA holds drill")
    for path, section in (("/", "Read the report"), (f"/story/{sid}", "Read the report"), ("/sources", "Add a website"),
                          (f"/sources/{db.one('SELECT id FROM sources LIMIT 1')['id']}", "Add a website"),
                          ("/weekly", "Get the weekly report"), ("/keywords", "Manage keywords"), ("/categories", "Manage keywords"), ("/runs", "Collect news now")):
        page = site.get(path).text
        assert page.count('id="usage"') == 1 and page.count('popovertarget="usage"') == 2, path  # one opens, one closes
        assert re.findall(r'<details name="usage" open><summary>([^<]+)', page) == [section], path  # the help for this page is open
        assert "<script" not in page and "style=" not in page
    with TestClient(web.app) as c:
        assert 'id="usage"' not in c.get("/login").text


def test_usage_names_real_buttons(site):
    """The instructions must match the words on the pages."""
    story("1", "PLA holds drill")
    help_text = re.search(r'<div id="usage".*?</div></div>', site.get("/").text, re.S).group(0)
    for link in re.findall(r'href="([^"]+)"', help_text):
        assert link in PAGES and site.get(link).status_code == 200
    sid = db.one("SELECT id FROM stories")["id"]
    db.q("INSERT INTO weekly (start, finish, state, report, pdf) VALUES ('2026-12-14', '2026-12-20', 'done', %s, '%%PDF')",
         (json.dumps({"brief": "A brief.", "developments": [{"text": "A drill."}], "connections": [], "finish": "2026-12-20"}),))
    db.q("UPDATE sources SET active = true, check_status = 'ready'")
    source = f"/sources/{db.one('SELECT id FROM sources LIMIT 1')['id']}"
    for path, words in (("/?text=PLA", ("Apply", "Clear all", "Export Excel", "Export all", "Military", "Energy &amp; Resources")), (f"/story/{sid}", ("Not defence related", "Save category")),
                        ("/sources", ("Add and check",)), (source, ("Pause collecting",)),
                        ("/keywords", ("Add or import", "Add many at once", "Context only", "Apply to ticked", "Categories")),
                        ("/weekly", ("Generate now", "Download PDF")), ("/categories", ("Add category", "Rename", "Remove")), ("/runs", ("Run now", "Save limits"))):
        page = visible(re.sub(r'<div id="usage".*?</div></div>', "", site.get(path).text, flags=re.S))
        for w in words:
            assert w in help_text and w in page, (path, w)


def test_usage_says_where_text_is_sent(site):
    help_text = visible(re.search(r'<div id="usage".*?</div></div>', site.get("/").text, re.S).group(0))
    assert "when a Groq key is set, the text of the articles is sent there" in help_text


def test_red_dot_replaces_the_words(site):
    zh = story("1", "海军演习", "Naval drill", "第一段。", "First part.")
    story("2", "海军演习开始", "Naval drill begins", sid=zh)
    en = story("3", "PLA holds drill", body="Text.")
    report = site.get("/").text
    assert report.count(DOT) == 1 and re.search(r"Naval drill( begins)?</a>&#8288;" + re.escape(DOT), report)
    page = site.get(f"/story/{zh}").text
    assert page.count(DOT) == 3  # the headline, the English text and the other report
    assert DOT not in site.get(f"/story/{en}").text
    for p in (report, page):
        assert "Machine translated" not in visible(p)
        assert "red dot marks English text" in visible(p)  # the Usage window says what it means


@pytest.mark.skipif(not export.available(), reason="the font is not in models/ (run models/get.py)")
def test_red_dot_in_pdf_files(site, monkeypatch):
    drawn, draw = [], export.Pdf.red_dot
    monkeypatch.setattr(export.Pdf, "red_dot", lambda self, *a: (drawn.append(a), draw(self, *a)))

    def pdf(path):
        drawn.clear()
        words = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(site.get(path).content)).pages)
        return words, len(drawn)
    zh = story("1", "海军演习", "Naval drill", "第一段。", "First part.")
    en = story("3", "PLA holds drill", body="Text.")
    words, dots = pdf("/export.pdf")
    assert dots == 2 and words.count("Machine translated") == 1 and "Machine translated from" not in words and "海军演习" in words  # the key and one headline
    words, dots = pdf(f"/story/{zh}/export.pdf")
    assert dots == 3 and words.count("Machine translated") == 1 and "第一段" in words  # the key, the headline and the English text
    words, dots = pdf(f"/story/{en}/export.pdf")
    assert dots == 0 and "Machine translated" not in words
    mixed = story("4", "PLA drill report", body="第一段。" * 9, body_en="First part.")  # an English source with a Chinese text
    words, dots = pdf(f"/story/{mixed}/export.pdf")
    assert dots == 2 and "First part." in words and words.count("Machine translated") == 1  # the key and the English text


def test_dot_sits_on_the_part_that_was_translated(site):
    sid = db.one("SELECT id FROM sources LIMIT 1")["id"]
    samples = [{"title": "Winter Solstice", "title_en": "Winter Solstice", "excerpt": "冬至", "excerpt_en": "Solstice text", "url": "https://e.cn/1", "ok": True},
               {"title": "海军演习", "title_en": "Naval drill", "excerpt": "训练", "excerpt_en": "Training text", "url": "https://e.cn/2", "ok": True}]
    db.q("UPDATE sources SET check_status = 'ready', check_report = %s WHERE id = %s", (json.dumps({"summary": "ok", "samples": samples}), sid))
    page = site.get(f"/sources/{sid}").text
    assert page.count(DOT) == 2 and f"Solstice text…&#8288;{DOT}" in page and f"Naval drill</a>&#8288;{DOT}" in page
    story("1", "PLA holds drill", body="第一段。" * 9, body_en="First part.")  # the headline was English, the text was not
    assert site.get("/").text.count(DOT) == 1 and f"First part.…&#8288;{DOT}" in site.get("/").text
