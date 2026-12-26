"""The Keywords page: pages, filters, letters, pasting many and changing several."""
import re
from html import escape

import pytest
from fastapi.testclient import TestClient
from test_core import close_pool, fresh  # noqa: F401  (fixtures)

from app import config, db, web


@pytest.fixture()
def site(fresh):  # noqa: F811
    with TestClient(web.app) as c:
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        c.token = re.search(r'name="csrf" value="([^"]+)"', c.get("/keywords").text).group(1)
        c.submit = lambda path, **data: c.post(path, data={"csrf": c.token, **data})
        yield c


def terms(html):
    return re.findall(r'aria-label="Tick ([^"]*)"', html)


def test_sign_in_and_csrf(fresh):  # noqa: F811
    with TestClient(web.app) as c:
        for path in ("/keywords", "/keywords-many", "/keywords-change"):
            assert c.post(path, data={"category": "military"}, follow_redirects=False).headers["location"] == "/login"
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        for path in ("/keywords", "/keywords-many", "/keywords-change"):
            assert c.post(path, data={"category": "military", "csrf": "bad"}).status_code == 403


def test_pages_hold_every_keyword_once(site):
    seen, page = [], 1
    while True:
        html = site.get(f"/keywords?state=all&page={page}").text
        got = terms(html)
        assert 0 < len(got) <= 50
        seen += got
        if ">Next<" not in html:
            break
        page += 1
    total = db.one("SELECT count(*) AS n FROM keywords")["n"]
    assert len(seen) == len(set(seen)) == total and page == -(-total // 50)
    shown = db.one("SELECT count(*) AS n FROM keywords WHERE enabled")["n"]
    last = terms(site.get(f"/keywords?page={-(-shown // 50)}").text)
    for junk in ("0", "-1", "x", "²", "99999", "9" * 40, ""):
        r = site.get("/keywords", params={"page": junk})
        assert r.status_code == 200 and terms(r.text)
    assert terms(site.get("/keywords?page=99999").text) == last
    assert site.get("/keywords?edit=x&weight=9&state=q&category=nope").status_code == 200
    assert site.get("/keywords?edit=" + "9" * 40).status_code == 200


def test_page_numbers():
    assert web.page_numbers(1, 1) == [1]
    assert web.page_numbers(1, 14) == [1, 2, 3, None, 14]
    assert web.page_numbers(7, 14) == [1, None, 5, 6, 7, 8, 9, None, 14]
    assert web.page_numbers(4, 5) == [1, 2, 3, 4, 5]
    assert web.page_numbers(5, 9) == [1, 2, 3, 4, 5, 6, 7, 8, 9]


def test_filters_and_category_counts(site):
    db.q("INSERT INTO keywords (en, zh, category, weight) VALUES ('100% ready', '百分百', 'military', 1), ('under_score', '下划线', 'internal-security', 2)")
    assert terms(site.get("/keywords", params={"text": "%"}).text) == ["100% ready"]
    assert terms(site.get("/keywords", params={"text": "_"}).text) == ["under_score"]
    assert terms(site.get("/keywords", params={"text": "下划"}).text) == ["under_score"]
    for query, where in (({}, "enabled"), ({"state": "off"}, "NOT enabled"), ({"state": "all", "weight": "2"}, "weight = 2"),
                         ({"text": "navy"}, "enabled AND (en ILIKE '%%navy%%' OR zh ILIKE '%%navy%%')")):
        html = site.get("/keywords", params=query).text
        for c, name in config.KEYWORD_CATEGORIES.items():
            n = db.one(f"SELECT count(*) AS n FROM keywords WHERE category = %s AND {where}", (c,))["n"]
            assert f">{escape(name)} ({n})</option>" in html
        n = db.one(f"SELECT count(*) AS n FROM keywords WHERE {where}", None if "%%" not in where else ())["n"]
        assert f">All categories ({n})</option>" in html
    page = site.get("/keywords?category=internal-security").text
    assert '<option value="internal-security" selected>Internal Security (' in page and "Clear all filters" in page
    assert "Clear all filters" not in site.get("/keywords").text


def test_letters_lead_to_the_right_page(site):
    html = site.get("/keywords").text
    links = re.findall(r'<a href="([^"]+)#(k\d+)">([A-Z]|0-9)</a>', html)
    assert len(links) > 15
    for href, anchor, letter in links:
        page = site.get(href.replace("&amp;", "&")).text
        first = re.search(rf'id="{anchor}".*?aria-label="Tick ([^"]*)"', page, re.S).group(1)
        assert web.letter_of(first) == letter
    db.q("DELETE FROM keywords WHERE en ILIKE 'z%%'")
    assert '<span aria-hidden="true">Z</span>' in site.get("/keywords").text


def test_paste_many(site):
    lines = "english, chinese\nquay crane test, 码头吊机\n海警试验，coast guard test\ntabbed\t制表\nsemi; 分号\nno chinese\n" \
            "PLA, 解放军\n只有中文\na, b, c\n\nquay crane test, 重复\n"
    r = site.submit("/keywords-many", lines=lines, category="internal-security", weight="1", back="category=internal-security&page=1")
    assert "5 added, 2 already there, 2 not readable" in r.text and "只有中文" in r.text and "a, b, c" in r.text
    got = {k["en"]: k for k in db.q("SELECT * FROM keywords WHERE origin = 'added'")}
    assert got["coast guard test"]["zh"] == "海警试验" and got["quay crane test"]["zh"] == "码头吊机" and got["no chinese"]["zh"] == ""
    assert {(k["category"], k["weight"], k["enabled"]) for k in got.values()} == {("internal-security", 1, True)}
    assert "category=internal-security" in str(r.url)
    big = "\n".join(f"bulk term {i}, 批量词{i}" for i in range(3000))
    assert "3000 added, 0 already there, 0 not readable" in site.submit("/keywords-many", lines=big, category="military", weight="2").text
    assert "0 added, 3000 already there" in site.submit("/keywords-many", lines=big, category="military", weight="2").text
    noise = "\n".join("字" * 500 for _ in range(200))  # the message must still fit in the cookie
    assert "200 not readable" in site.submit("/keywords-many", lines=noise, category="military", weight="2").text
    assert "Paste at least one" in site.submit("/keywords-many", lines=" \n", category="military").text


def test_change_several(site):
    ids = [r["id"] for r in db.q("SELECT id FROM keywords WHERE enabled ORDER BY id LIMIT 3")]
    look = lambda column: {r[column] for r in db.q("SELECT * FROM keywords WHERE id = ANY(%s)", (ids,))}
    here = "text=a&page=2"
    assert "Tick at least one" in site.submit("/keywords-change", todo="off", back=here).text
    assert "Choose what to do" in site.submit("/keywords-change", ids=ids, back=here).text
    for bad in ("weight:9", "category:nope", "drop", "on:1"):
        assert "Choose what to do" in site.submit("/keywords-change", ids=ids, todo=bad).text
    r = site.submit("/keywords-change", ids=ids, todo="off", back=here)
    assert "3 keywords turned off" in r.text and str(r.url).endswith("/keywords?text=a&page=2#list") and look("enabled") == {False}
    site.submit("/keywords-change", ids=ids, todo="on")
    site.submit("/keywords-change", ids=ids, todo="weight:0")
    site.submit("/keywords-change", ids=ids, todo="category:infrastructure")
    assert (look("enabled"), look("weight"), look("category")) == ({True}, {0}, {"infrastructure"})
    r = site.submit("/keywords-change", ids=ids, todo="delete", back=here)
    assert "Delete 3 keywords?" in r.text and len(look("id")) == 3  # nothing is deleted before confirming
    assert 'href="/keywords?text=a&amp;page=2#list"' in r.text
    assert "3 keywords deleted" in site.submit("/keywords-change", ids=ids, todo="delete", confirmed="yes").text and not look("id")
    one = db.one("SELECT id FROM keywords WHERE enabled LIMIT 1")["id"]
    site.submit("/keywords-change", toggle=one, ids=[one], todo="delete")
    assert db.one("SELECT enabled FROM keywords WHERE id = %s", (one,))["enabled"] is False
    assert site.get("/keywords?tick=1").text.count(" checked") == 50


def test_saving_returns_to_the_same_place(site):
    row = db.one("SELECT * FROM keywords WHERE enabled AND category = 'military' ORDER BY lower(en) DESC LIMIT 1")
    last = -(-db.one("SELECT count(*) AS n FROM keywords WHERE enabled AND category = 'military'")["n"] // 50)
    r = site.submit("/keywords", id=row["id"], en=row["en"], zh=row["zh"], category="military", weight="1", back="category=military")
    assert last > 2 and r.url.query == f"category=military&page={last}".encode() and r.url.fragment == f"k{row['id']}" and f'id="k{row["id"]}"' in r.text
    page = site.get(f"/keywords?category=military&page=2&edit={row['id']}").text
    form = page[page.index("Edit keyword"):page.index('class="filters"')]  # open, above the filters and the table
    assert f'name="id" value="{row["id"]}"' in form and "Save changes" in form
    assert re.search(rf'href="/keywords\?category=military&amp;page=2#k{row["id"]}">Cancel</a>', form)
    assert 'name="back" value="category=military&amp;page=2"' in page
    for evil in ("https://evil.example/", "//evil.example", "next=//evil.example&page=2", "page=1%0d%0aSet-Cookie:x=1", "text=" + "x" * 5000):
        r = site.post("/keywords-change", data={"csrf": site.token, "back": evil}, follow_redirects=False)
        assert re.fullmatch(r"/keywords(\?[\w=&%+.-]*)?#list", r.headers["location"]) and "evil" not in r.headers["location"]


def test_messy_pasted_lines():
    text = """\ufeff"radar picket","雷达哨舰"
1. carrier killer, 航母杀手
12、quay crane，码头吊机。
- bullet item
• dot item
"drill, live-fire", "实弹演习"
zero\u200bwidth term, 零宽
055 destroyer, 055型驱逐舰
3.5 generation fighter, 三代半战机
U.S. Navy, 美国海军
full stop term.
two in one, 中文一/中文二
...
"""
    pairs, bad = web.read_keyword_lines(text)
    assert pairs == [("radar picket", "雷达哨舰"), ("carrier killer", "航母杀手"), ("quay crane", "码头吊机"), ("bullet item", ""), ("dot item", ""),
                     ("drill, live-fire", "实弹演习"), ("zerowidth term", "零宽"), ("055 destroyer", "055型驱逐舰"),
                     ("3.5 generation fighter", "三代半战机"), ("U.S. Navy", "美国海军"), ("full stop term", "")]
    assert bad == ["two in one, 中文一/中文二", "..."]


def test_keyword_that_is_turned_off_is_shown(site):
    row = db.one("SELECT * FROM keywords WHERE NOT enabled ORDER BY id LIMIT 1")
    r = site.submit("/keywords", en=row["en"].upper(), category="military")
    assert "already in the list, but turned off" in r.text and f'id="k{row["id"]}"' in r.text and r.url.fragment == f"k{row['id']}"
    assert "1 of those already there is turned off" in site.submit("/keywords-many", lines=row["en"], category="military").text
    page = site.get("/keywords", params={"text": row["en"], "category": row["category"]}).text
    assert terms(page) or "hidden by the" in page
    db.q("INSERT INTO keywords (en, zh, category, enabled) VALUES ('quite unique', '', 'military', false)")
    assert "1 more is hidden by the" in site.get("/keywords?text=quite+unique").text


def test_single_form_and_files_with_odd_content(site):
    assert "holds Chinese text" in site.submit("/keywords", en="海警", category="military").text
    assert "has been deleted" in site.submit("/keywords", id=987654, en="gone", category="military").text
    assert "Added" in site.submit("/keywords", en="nul\0 term", category="military").text and db.one("SELECT 1 FROM keywords WHERE en = 'nul term'")
    assert "too much text" in site.submit("/keywords-many", lines="x, y\n" * 300_000, category="military").text
    db.q("INSERT INTO keywords (en, zh, category, ignore) VALUES (%s, '', 'military', '-dash|x'), ('=sum', '', 'military', %s)", ("'quoted", "'y"))
    everything = lambda: db.q("SELECT en, zh, category, weight, enabled, coalesce(ignore, '') AS ignore FROM keywords ORDER BY lower(en)")
    before, exported = everything(), site.get("/keywords.csv").content
    send = lambda data: site.post("/keywords-import", data={"csrf": site.token}, files={"file": ("k.csv", data)}).text
    assert "rows skipped" not in send(exported) and everything() == before
    assert "over 2 MB" in send(b"english,category\n" + b"x" * 2_000_000)
    assert "must name the columns" in send(b"term,group\nx,military\n")
    name = config.KEYWORD_CATEGORIES["military"]
    assert "1 keywords added" in send(f"English,Category\nnew one,{name}\n".encode()) and db.one("SELECT category FROM keywords WHERE en = 'new one'")["category"] == "military"


def test_page_starts_with_the_filters_and_one_section_adds(site):
    page = site.get("/keywords").text
    assert page.index('class="filters"') < page.index('<div id="list">') < page.index('<details class="adding"') and page.count("<summary>Add or import</summary>") == 1
    adding = page[page.index('<details class="adding"'):]
    for words in ("Add a keyword", "Add many at once", "Add keywords", 'action="/keywords-import"', 'href="/keywords.csv"'):
        assert words in adding
    assert "Apply to ticked" in page and 'href="/categories"' in page and "Edit keyword" not in page
    assert '<details class="adding" id="add">' in page
    page = site.get("/keywords?category=internal-security&add=1").text
    assert '<details class="adding" id="add" open>' in page and page.count('<option value="internal-security" selected>') == 3
