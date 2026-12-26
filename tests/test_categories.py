"""Categories: the starter rows, and creating, renaming and removing them."""
import csv
import io
import json
import re
import threading

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pypdf import PdfReader
from test_core import TODAY, close_pool, fresh  # noqa: F401  (fixtures)

from app import categories, config, db, export, match, model, web


@pytest.fixture(autouse=True)
def restored(monkeypatch):
    """Other tests expect the starter categories."""
    monkeypatch.setattr(config, "CATEGORIES", config.CATEGORIES)
    monkeypatch.setattr(config, "KEYWORD_CATEGORIES", config.KEYWORD_CATEGORIES)


@pytest.fixture()
def site(fresh):  # noqa: F811
    with TestClient(web.app) as c:
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        c.token = re.search(r'name="csrf" value="([^"]+)"', c.get("/categories").text).group(1)
        c.submit = lambda path, **data: c.post(path, data={"csrf": c.token, **data})
        yield c


def keys():
    return [r["key"] for r in db.q("SELECT key FROM categories ORDER BY position, key")]


def story(category, tags=(), title="PLA holds drill", status="relevant", keyword_ids=()):
    sid = db.one("INSERT INTO stories (status, category, tags, published_on) VALUES (%s, %s, %s, %s) RETURNING id", (status, category, list(tags), TODAY))["id"]
    db.q("""INSERT INTO articles (story_id, source_id, url, title, body, lang, published_on, text_hash, keyword_ids)
            VALUES (%s, (SELECT min(id) FROM sources), %s, %s, 'Some text.', 'en', %s, %s, %s)""",
         (sid, f"https://e.cn/{sid}", title, TODAY, str(sid), list(keyword_ids)))
    return sid


def get(sid):
    return db.one("SELECT category, tags FROM stories WHERE id = %s", (sid,))


def test_old_database_gets_the_starter_rows_once(fresh):  # noqa: F811
    assert keys() == list(config.STARTER_CATEGORIES) == list(config.CATEGORIES)
    assert list(config.KEYWORD_CATEGORIES) == [*config.STARTER_CATEGORIES, "general"]
    before = db.q("SELECT id, category FROM keywords ORDER BY id")
    sid = story("technological", ["military"])
    db.q("DROP TABLE categories")  # as the previous version left it
    db.init()
    assert keys() == list(config.STARTER_CATEGORIES)
    assert db.q("SELECT id, category FROM keywords ORDER BY id") == before and get(sid) == {"category": "technological", "tags": ["military"]}
    categories.remove("infrastructure", "military")
    db.init()  # the next start
    assert "infrastructure" not in keys() and "infrastructure" not in config.CATEGORIES


def test_new_dicts_and_changes_by_another_process(site):
    old = config.CATEGORIES
    copy = dict(old)
    db.q("UPDATE categories SET name = 'Renamed elsewhere' WHERE key = 'military'")
    for path in ("/keywords", "/categories"):
        assert "Renamed elsewhere" in site.get(path).text
    assert old == copy and config.CATEGORIES is not old
    db.q("INSERT INTO categories (key, name) VALUES ('cyber', 'Cyber')")
    model.step()
    assert "- cyber: Cyber" in model.system() and "cyber" in model.schema()["properties"]["category"]["enum"]
    assert "cyber" in model.schema()["properties"]["tags"]["items"]["enum"]


def test_only_signed_in_and_with_the_token(site):
    for path in ("/categories", "/categories/military", "/categories/military/remove"):
        assert site.post(path, data={"name": "X", "to": "internal-security", "csrf": "bad"}).status_code == 403
    site.cookies.clear()
    for path in ("/categories", "/categories/military/remove"):
        assert site.get(path, follow_redirects=False).headers["location"] == "/login"
        assert site.post(path, data={"name": "X", "to": "internal-security"}, follow_redirects=False).headers["location"] == "/login"
    assert keys() == list(config.STARTER_CATEGORIES)


def test_create(site):
    r = site.submit("/categories", name="  Cyber \u200b and   space ")
    assert "Category added." in r.text and 'href="/keywords?category=cyber-and-space&amp;add=1#add"' in r.text and "no keywords yet" in r.text
    assert config.CATEGORIES["cyber-and-space"] == "Cyber and space" and list(config.KEYWORD_CATEGORIES)[-1] == "general"
    for name in ("cyber AND space", "Ｃyber and space", "general china CONTEXT", "", "   ", "\u200b", "...", "x" * 61):
        n = len(keys())
        assert "Nothing was saved" in site.submit("/categories", name=name).text and len(keys()) == n
    assert "Category added." in site.submit("/categories", name="x" * 60).text
    # Keys are plain, unique and never one with a meaning of its own
    for name, key in (("网络战", "category"), ("太空", "category-2"), ("General", "general-2"), ("None", "none-2"),
                      ("Internal-security", "internal-security-2"), ("Défense/../?&", "defense"), ("defense", "defense-2")):
        site.submit("/categories", name=name)
        assert config.CATEGORIES[key] == name
    assert all(re.fullmatch(r"[a-z0-9-]+", k) for k in keys())


def test_rename_and_html_in_names(site):
    evil = '<b>"x"</b> & \'co\''
    r = site.submit("/categories/internal-security", name=evil)
    assert "Category renamed" in r.text and config.CATEGORIES["internal-security"] == evil
    sid = story("internal-security", ["military"])
    story("military", ["internal-security"])
    for path in ("/", "/?category=internal-security", f"/story/{sid}", "/keywords", "/keywords?category=internal-security", "/categories", "/categories?edit=internal-security",
                 "/categories/internal-security/remove", "/categories/military/remove"):
        page = site.get(path).text
        assert "<b>" not in page and "&lt;b&gt;&#34;x&#34;" in page
    assert site.submit("/categories/internal-security", name="SEAS").status_code == 200 and "Category renamed" in site.submit("/categories/internal-security", name="Seas").text
    assert "already a category" in site.submit("/categories/internal-security", name="MILITARY").text and config.CATEGORIES["internal-security"] == "Seas"
    for key in ("general", "nope", "None"):
        assert "no longer exists" in site.submit(f"/categories/{key}", name="Other").text
    assert "Other" not in config.KEYWORD_CATEGORIES.values() and get(sid)["category"] == "internal-security"


def test_remove_moves_everything(site):
    word = db.one("SELECT id FROM keywords WHERE category = 'infrastructure' LIMIT 1")["id"]
    n = db.one("SELECT count(*) AS n FROM keywords WHERE category = 'infrastructure'")["n"]
    a, b, c = story("infrastructure", ["military", "internal-security"]), story("military", ["infrastructure", "internal-security"]), story("technological", ["internal-security", "infrastructure", "military"])
    d, e = story("technological", ["infrastructure"]), story("infrastructure", status="rejected")
    db.q("INSERT INTO summaries (day, state, points) VALUES (%s, 'done', %s)",
         (TODAY, json.dumps([{"category": "infrastructure", "text": "One", "story_ids": [a]}, {"category": "internal-security", "text": "Two", "story_ids": [b]}])))
    db.q("INSERT INTO weekly (start, finish, report) VALUES ('2026-12-14', '2026-12-20', %s), ('2026-12-07', '2026-12-13', NULL)",
         (json.dumps({"brief": "B", "developments": [{"category": "infrastructure", "text": "One"}, {"category": "internal-security"}]}),))
    page = site.get("/categories/infrastructure/remove").text
    assert f"It holds {n} keywords and 2 stories. 3 more stories list it" in page
    assert 'value="internal-security"' in page and 'value="infrastructure"' not in page and 'value="general"' not in page
    everything = lambda: [db.one(f"SELECT count(*) AS n FROM {t}")["n"] for t in ("keywords", "stories", "articles")]  # noqa: E731
    before = everything()
    for to in ("", "infrastructure", "general", "nope"):
        r = site.submit("/categories/infrastructure/remove", to=to)
        assert "choose the category" in r.text and r.url.path == "/categories/infrastructure/remove" and "infrastructure" in keys()
    r = site.submit("/categories/infrastructure/remove", to="military")
    assert f"is removed. {n} keywords and 2 stories moved to &#34;Military&#34;." in r.text and r.url.path == "/categories"
    assert "infrastructure" not in keys() and everything() == before
    assert db.one("SELECT category FROM keywords WHERE id = %s", (word,))["category"] == "military"
    assert get(a) == {"category": "military", "tags": ["internal-security"]} and get(b) == {"category": "military", "tags": ["internal-security"]}
    assert get(c) == {"category": "technological", "tags": ["internal-security", "military"]} and get(d) == {"category": "technological", "tags": ["military"]}
    assert get(e) == {"category": "military", "tags": []}
    assert [(p["category"], p["text"]) for p in db.one("SELECT points FROM summaries")["points"]] == [("military", "One"), ("internal-security", "Two")]
    report = db.one("SELECT report FROM weekly WHERE report IS NOT NULL")["report"]
    assert report == {"brief": "B", "developments": [{"category": "military", "text": "One"}, {"category": "internal-security"}]}
    # Gone meanwhile, for example in another tab
    for r in (site.get("/categories/infrastructure/remove"), site.submit("/categories/infrastructure/remove", to="military"), site.get("/categories/general/remove"),
              site.submit("/categories/general/remove", to="military")):
        assert "no longer exists" in r.text and r.url.path == "/categories"


def test_report_and_exports_after_a_removal(site):
    sid = story("infrastructure", title="Troops train on the plateau")
    story("military")  # with two sections, the PDF names each
    site.submit("/categories/infrastructure/remove", to="diplomatic")
    page = site.get("/").text
    assert "Diplomatic <span>1</span>" in page and "Infrastructure" not in page
    assert site.get("/?category=infrastructure").status_code == 200  # an old bookmark
    assert "Troops train" in site.get("/?category=diplomatic").text
    rows = [r for r in load_workbook(io.BytesIO(site.get("/export.xlsx?section=diplomatic").content)).active.iter_rows(values_only=True)]
    assert any("Troops train" in str(x) for r in rows for x in r)
    if export.available():
        for path in ("/export.pdf", "/export.pdf?section=diplomatic", f"/story/{sid}/export.pdf"):
            text = PdfReader(io.BytesIO(site.get(path).content)).pages[0].extract_text()
            assert "Diplomatic" in text and "Infrastructure" not in text


def test_last_category_stays(site):
    for key in [k for k in keys() if k != "military"]:
        categories.remove(key, "military")
    assert keys() == ["military"] and "/remove" not in site.get("/categories").text
    for r in (site.get("/categories/military/remove"), site.submit("/categories/military/remove", to="military")):
        assert "last category cannot be removed" in r.text and r.url.path == "/categories"
    assert keys() == ["military"]
    # Military itself can go once there is another. New stories then need another default
    key = categories.add("Everything")
    categories.remove("military", key)
    sid = story(None, status="pending", title="No keyword here")
    model.step()
    assert get(sid)["category"] == key
    assert not db.one("SELECT 1 FROM keywords WHERE category NOT IN (%s, 'general')", (key,))


def test_removes_at_the_same_time(site):
    """Each wants to move its stories to the other. Only one can win."""
    for _ in range(5):
        a, b = categories.add("Side A"), categories.add("Side B")
        sids, out, start = [story(a), story(b)], [], threading.Barrier(2)

        def go(key, to):
            start.wait()
            try:
                out.append(categories.remove(key, to) and "done")
            except categories.Refused:
                out.append("refused")
        threads = [threading.Thread(target=go, args=x) for x in ((a, b), (b, a))]
        [t.start() for t in threads]
        [t.join() for t in threads]
        left = [k for k in (a, b) if k in keys()]
        assert sorted(out) == ["done", "refused"] and len(left) == 1
        assert {get(s)["category"] for s in sids} == set(left)
        categories.remove(left[0], "military")


def test_unknown_category_left_by_a_race(site):
    """The worker may save a story or a keyword just as its category goes."""
    kid = db.one("INSERT INTO keywords (en, zh, category) VALUES ('0 ghost term', '', 'ghost') RETURNING id")["id"]
    sid = story("ghost", ["ghost2"])
    for path in ("/", "/?day=all", "/?category=ghost", f"/story/{sid}", "/keywords", "/keywords?category=ghost", f"/keywords?edit={kid}",
                 "/categories", "/categories/military/remove", "/export.xlsx", "/export.xlsx?section=none", "/keywords.csv"):
        assert site.get(path).status_code == 200, path
    assert "No category <span>1</span>" in site.get("/").text and "<td>No category</td>" in site.get("/keywords").text
    if export.available():
        assert site.get("/export.pdf").status_code == 200 and site.get(f"/story/{sid}/export.pdf").status_code == 200
    m = match.load_matcher()
    assert m.category([kid]) is None
    other = db.one("SELECT id, category FROM keywords WHERE enabled AND weight = 1 AND category <> 'general' LIMIT 1")
    assert m.category([kid, other["id"]]) == other["category"]


def test_keywords_and_csv_with_a_new_category(site):
    site.submit("/categories", name="Space")
    assert "added" in site.submit("/keywords-many", lines="lunar relay, 中继星", category="space", weight="2").text
    ids = [r["id"] for r in db.q("SELECT id FROM keywords WHERE category = 'economic' LIMIT 2")]
    assert "2 keywords moved to Space" in site.submit("/keywords-change", ids=ids, todo="category:space").text
    assert ">Space (3)</option>" in site.get("/keywords?state=all").text
    exported = site.get("/keywords.csv").content
    assert sum(r["category"] == "space" for r in csv.DictReader(io.StringIO(exported.decode("utf-8-sig")))) == 3
    send = lambda data: site.post("/keywords-import", data={"csrf": site.token}, files={"file": ("k.csv", data)}).text  # noqa: E731
    # A category may be named like the key of another. The export must still come back unchanged
    site.submit("/categories", name="Internal-security")
    before = db.q("SELECT id, category FROM keywords ORDER BY id")
    assert "rows skipped" not in send(exported) and db.q("SELECT id, category FROM keywords ORDER BY id") == before
    assert "1 rows skipped" in send(b"english,category\nterm a,SPACE\nterm b,INTERNAL-SECURITY\nterm c,ENERGY-RESOURCES\nterm d,nowhere\n")
    got = {r["en"]: r["category"] for r in db.q("SELECT en, category FROM keywords WHERE en LIKE 'term _'")}
    assert got == {"term a": "space", "term b": "internal-security-2", "term c": "energy-resources"}
    # A story matching only the new category's keyword lands there
    kid = db.one("SELECT id FROM keywords WHERE en = 'lunar relay'")["id"]
    sid = story(None, status="pending", title="China launches lunar relay", keyword_ids=[kid])
    model.step()
    assert get(sid)["category"] == "space" and "Space <span>1</span>" in site.get("/").text
