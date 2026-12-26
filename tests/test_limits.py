"""How far back a run collects, and how much it takes from one website."""
import datetime as dt
import random
import re

from fastapi.testclient import TestClient
from test_core import LONG, TODAY, FakeFetcher, close_pool, fresh, html  # noqa: F401

from app import collect, config, db, gdelt, match, rsshub, web

SITE = "https://news.example.com/"
TOPICS = ["harbour tugboats", "mountain radar", "satellite antenna", "desert artillery", "river bridge", "winter clothing", "submarine rescue", "airport runway"]


def limits(age, per_source):
    db.save_setting("max_age", age)
    db.save_setting("max_per_source", per_source)


def ago(days):
    return TODAY - dt.timedelta(days=days)


def website(monkeypatch, ages):
    """A site with one article per age in days. None: the article shows no date anywhere."""
    f, links = FakeFetcher(), []
    f.pages = {}
    for n, age in enumerate(ages):
        url = SITE + (f"{ago(age):%Y%m/%d}/story-{n}.html" if age is not None else f"china-navy-holds-drill-{n}.html")
        f.pages[url] = html(f"PLA {TOPICS[n]} exercise", f"The PLA trained with {TOPICS[n]}. " * 12, url)
        links.append(f'<a href="{url}">PLA {TOPICS[n]} exercise</a>')
    f.pages[SITE] = html("News", "x", SITE)
    f.pages[SITE].content = f"<html><body>{''.join(links)}</body></html>".encode()
    monkeypatch.setattr(collect, "Fetcher", lambda: f)
    db.q("INSERT INTO sources (name, url, kind, method, active) VALUES ('T', %s, 'press', 'page', true)", (SITE,))


def run():
    rid = db.one("INSERT INTO runs (trigger) VALUES ('manual') RETURNING id")["id"]
    collect.run(rid)
    r = db.one("SELECT * FROM runs WHERE id = %s", (rid,))
    assert r["state"] == "done", r["error"]
    return r


def saved():
    return sorted((TODAY - r["d"]).days for r in db.q("SELECT published_on AS d FROM articles"))


def test_website_age_and_undated(fresh, monkeypatch):
    website(monkeypatch, [0, 7, 8, 40, None])
    r = run()
    assert saved() == [0, 7] and r["since"] == ago(7)
    assert (r["stats"]["T"]["old"], r["stats"]["T"]["undated"], r["stats"]["T"]["new"]) == (2, 1, 2)
    again = run()["stats"]["T"]
    assert (again["old"], again["undated"], again["new"]) == (0, 0, 0)  # each skipped link is counted once


def test_rsshub_age_and_undated(fresh, monkeypatch):
    items = [{"url": f"http://www.example.cn/{n}", "title": f"东部战区海军组织{t}演习", "date": d, "body": f"东部战区海军近日组织{t}演习。" * 12}
             for n, (t, d) in enumerate([("实弹射击", ago(1)), ("防空反导", ago(9)), ("海上补给", None)])]
    monkeypatch.setattr(rsshub, "items", lambda f, url: [dict(i) for i in items])
    monkeypatch.setattr(collect, "Fetcher", FakeFetcher)
    db.q("INSERT INTO sources (name, url, kind, lang, method, active) VALUES ('R', 'rsshub:/x/y', 'state_media', 'zh', 'feed', true)")
    n = run()["stats"]["R"]
    assert saved() == [1] and (n["old"], n["undated"]) == (1, 1)


def test_gdelt_age(fresh, monkeypatch):
    found = [{"url": f"http://a{n}.example.com/{n}", "key": f"https://a{n}.example.com/{n}", "host": f"a{n}.example.com",
              "title": f"PLA Navy holds {TOPICS[n]} exercise", "date": ago(d), "matched": True} for n, d in enumerate([1, 3, 20])]
    monkeypatch.setattr(gdelt, "links", lambda m, c: ([dict(i) for i in found], "20261222103000"))
    monkeypatch.setattr(collect, "Fetcher", FakeFetcher)
    limits("2", "80")
    n = run()["stats"]["GDELT news index"]
    assert saved() == [1] and n["old"] == 2


def test_since_the_last_run(fresh, monkeypatch):
    now = dt.datetime.now(dt.timezone.utc)
    assert collect.oldest_day(config.LAST_RUN) == ago(config.MAX_AGE_DAYS)  # never read
    assert collect.oldest_day(config.LAST_RUN, now - dt.timedelta(days=12)) == ago(13)
    # A site that was down in the last run catches up, even though that run finished
    website(monkeypatch, [0, 2, 4, 6])
    limits(config.LAST_RUN, "80")
    db.q("UPDATE sources SET last_ok_at = now() - interval '4 days' WHERE name = 'T'")
    f = collect.Fetcher()
    pages, f.pages = f.pages, {}
    assert run()["stats"]["T"]["failed"]
    f.pages = pages
    n = run()["stats"]["T"]
    assert saved() == [0, 2, 4] and n["since"] == str(ago(5)) and n["old"] == 1


def test_limit_changed_during_a_run(fresh, monkeypatch):
    website(monkeypatch, [0, 3, 5])
    limits("1", "80")
    real = collect.list_items
    monkeypatch.setattr(collect, "list_items", lambda f, s: (limits("7", "80"), real(f, s))[1])  # saved while the run is going
    assert run()["stats"]["T"]["old"] == 2
    run()
    assert saved() == [0, 3, 5]


def test_links_skipped_by_an_older_version_are_tried_once_more(fresh, monkeypatch):
    website(monkeypatch, [0, 5, 40])
    db.q("INSERT INTO links (url, outcome, attempts) SELECT unnest(%s::text[]), 'old', 3", ([collect.dedupe_key(u) for u in collect.Fetcher().pages if u != SITE],))
    assert run()["stats"]["T"]["old"] == 1 and saved() == [0, 5]
    assert run()["stats"]["T"]["old"] == 0


def test_gdelt_pages_without_a_date(fresh, monkeypatch):
    f = FakeFetcher()
    f.pages = {"http://a.example.com/x": html("PLA Navy holds harbour exercise", "The PLA Navy trained in the harbour. " * 12, "http://a.example.com/x")}
    monkeypatch.setattr(collect, "Fetcher", lambda: f)
    found = [{"url": f"http://{h}.example.com/x", "key": f"https://{h}.example.com/x", "host": f"{h}.example.com", "title": t, "date": None, "seen": TODAY,
              "matched": True} for h, t in (("a", "PLA Navy holds harbour exercise"), ("b", "PLA Army holds desert artillery drill"))]
    monkeypatch.setattr(gdelt, "links", lambda m, c: ([dict(i) for i in found], "20261222103000"))
    n = run()["stats"]["GDELT news index"]
    assert n["undated"] == 1  # the page opened and shows no date
    assert [r["title"] for r in db.q("SELECT title FROM articles")] == ["PLA Army holds desert artillery drill"]  # would not open: headline kept


def test_overlapping_runs_save_nothing_twice(fresh, monkeypatch):
    website(monkeypatch, [0, 1, 2])
    limits(config.LAST_RUN, "80")
    assert run()["stats"]["T"]["new"] == 3
    second = run()
    assert second["since"] == ago(1) and second["stats"]["T"]["new"] == 0
    assert db.one("SELECT count(*) AS n FROM articles")["n"] == db.one("SELECT count(*) AS n FROM stories")["n"] == 3


def test_widening_the_limit_tries_old_links_again(fresh, monkeypatch):
    website(monkeypatch, [0, 5, 10, None])
    limits("2", "80")
    run()
    assert saved() == [0]
    limits("1", "80")  # narrower: nothing is released
    assert db.one("SELECT count(*) AS n FROM links WHERE outcome = 'old'")["n"] == 2
    limits("7", "80")
    n = run()["stats"]["T"]
    assert saved() == [0, 5] and (n["new"], n["old"], n["undated"]) == (1, 0, 0)  # the third is still too old, and not counted twice
    limits("1", "80")
    run()
    assert saved() == [0, 5]  # saved articles stay


def test_limit_per_website(fresh, monkeypatch):
    website(monkeypatch, [0, 1, 2, 3, 4])
    db.save_setting("max_per_source", 2)
    run()
    assert saved() == [0, 1]  # the newest come first
    run()
    assert saved() == [0, 1, 2, 3]


def test_limits_on_the_runs_page(fresh):
    db.q("INSERT INTO runs (trigger, state, started_at, finished_at, stats) VALUES ('manual', 'done', now(), now(), %s)",  # made by an older version
         ('{"Old source": {"links": 1, "new": 1, "duplicates": 0, "matched": 0, "errors": 0}}',))
    form = {"age": "last_run", "per_source": "25"}
    with TestClient(web.app) as c:
        assert c.post("/runs/limits", data=form, follow_redirects=False).headers["location"] == "/login"
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        assert c.post("/runs/limits", data={**form, "csrf": "bad"}).status_code == 403
        page = c.get("/runs").text
        assert "Old source" in page and '<option value="7" selected>' in page and '<option value="80" selected>' in page
        form["csrf"] = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        for bad in ({"age": "400"}, {"age": "x"}, {"age": ""}, {"per_source": "100000"}, {"per_source": "-1"}):
            assert c.post("/runs/limits", data={**form, **bad}).status_code == 400
        assert db.q("SELECT key, value FROM settings") == [{"key": "category_set", "value": "2"}]
        page = c.post("/runs/limits", data=form).text
        assert "Saved." in page and '<option value="last_run" selected>' in page and '<option value="25" selected>' in page
        db.q("INSERT INTO runs (trigger, state) VALUES ('manual', 'running')")
        page = c.get("/runs").text
        assert "A run is in progress" in page and "http-equiv" not in page  # reloading would undo an unsaved choice
        db.q("UPDATE runs SET since = %s, stats = %s", (ago(3), '{"S": {"links": 9, "new": 1, "duplicates": 0, "matched": 0, "old": 5, "undated": 2, "errors": 0}}'))
        assert "Left out 5 as too old and 2 without a date" in c.get("/runs").text


def test_quick_matching_finds_what_every_pattern_finds(fresh):
    kw = db.q("SELECT * FROM keywords")
    kw += [{**kw[0], "id": 90000 + n, "en": en, "zh": "", "ignore": ig} for n, (en, ig) in enumerate(
        [("frigate", None), ("Type 055", None), ("J-20", None), ("café drill", None), ("élan", None), ("PLA", "foo"), ("(secret) base", None)])]
    m = match.Matcher(kw)
    texts = ["Two frigates and a type  055 sailed", "J-20s? A J-20 flew", "J 20", "CAFÉ DRILL at the élan", "PLAfoo", "the (secret) base", "", "frigates' x_frigate"]
    rng = random.Random(1)
    texts += [" ".join(rng.sample([k["en"] for k in kw], 12)) for _ in range(40)] + [LONG]
    for t in texts:
        slow = [i for i, rx in m.en if rx.search(m.ignore[i].sub(" ", t) if i in m.ignore else t)]
        assert m.find(t, "en") == slow, t
