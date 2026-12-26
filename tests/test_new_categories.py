"""The change to the present categories: an old database is moved once, and how stories are sorted now."""
import csv
import json

import pytest
from test_core import TODAY, close_pool, fresh  # noqa: F401  (fixtures)

from app import categories, config, db, match

OLD = {"pla": "PLA forces", "exercises": "Drills (renamed)", "diplomacy": "Defence diplomacy", "weapons": "Weapons and technology", "taiwan": "Taiwan Strait",
       "scs": "South and East China Seas", "border": "India and land borders", "industry": "Defence industry and policy"}
# Some rows of the first starter list, as it was
WORDS = [("China", "中国", "general", 0, True, "your list"), ("PLA", "解放军", "pla", 2, True, "your list"), ("space station", "空间站", "general", 0, True, "your list"),
         ("air show", "航展", "weapons", 1, True, "your list"), ("missile", "导弹", "weapons", 1, True, "your list"),
         ("Taiwan independence", "台独", "taiwan", 2, True, "suggested"), ("hypersonic", "高超音速", "weapons", 2, False, "suggested"),
         ("gallium", "镓", "industry", 1, False, "suggested"), ("cross-strait", "两岸关系", "taiwan", 1, False, "suggested"),
         ("parachuting", "伞降", "exercises", 1, False, "suggested")]


@pytest.fixture(autouse=True)
def restored(monkeypatch):
    """Other tests expect the starter categories."""
    monkeypatch.setattr(config, "CATEGORIES", config.CATEGORIES)
    monkeypatch.setattr(config, "KEYWORD_CATEGORIES", config.KEYWORD_CATEGORIES)


@pytest.fixture()
def old(fresh):  # noqa: F811
    """A database as the version with the first eight categories left it."""
    db.q("TRUNCATE stories, keywords, categories, summaries, weekly, settings RESTART IDENTITY CASCADE")
    for key, name in OLD.items():
        db.q("INSERT INTO categories (key, name) VALUES (%s, %s)", (key, name))
    for w in WORDS:
        word(*w)


def word(en, zh, category, weight=1, enabled=True, origin="added"):
    db.q("INSERT INTO keywords (en, zh, category, weight, enabled, origin, ignore) VALUES (%s, %s, %s, %s, %s, %s, '')", (en, zh, category, weight, enabled, origin))


def kw(en):
    return db.one("SELECT * FROM keywords WHERE en = %s", (en,))


def story(category, words=(), title="Some headline", by="keywords", tags=()):
    sid = db.one("INSERT INTO stories (status, category, tags, classified_by) VALUES ('relevant', %s, %s, %s) RETURNING id", (category, list(tags), by))["id"]
    db.q("""INSERT INTO articles (story_id, source_id, url, title, body, lang, text_hash, keyword_ids)
            VALUES (%s, (SELECT min(id) FROM sources), %s, %s, 'Some text.', 'en', %s, %s)""",
         (sid, f"https://e.cn/{sid}", title, str(sid), [kw(w)["id"] for w in words]))
    return sid


def get(sid):
    s = db.one("SELECT category, tags FROM stories WHERE id = %s", (sid,))
    return s["category"], s["tags"]


def seed():
    with open(db.ROOT / "seed/keywords.csv", encoding="utf-8") as f:
        return {r["english"]: r for r in csv.DictReader(f)}


def everything():
    return {t: db.q(f"SELECT * FROM {t} ORDER BY 1") for t in ("categories", "keywords", "stories", "articles", "summaries", "weekly", "settings", "sources")}


def test_keywords_follow_the_starter_list(old):
    word("Zebra unit", "斑马部队", "weapons", 2)
    word("Zebra talks", "", "diplomacy")
    word("Zebra market", "", "industry", 0, False)
    db.q("UPDATE keywords SET weight = 2, ignore = '导弹艇' WHERE en = 'missile'")  # changed by the owner
    db.q("UPDATE keywords SET enabled = false WHERE en = 'PLA'")
    kept = "SELECT id, en, zh, weight, origin, ignore FROM keywords WHERE id <= %s ORDER BY id"
    last = db.one("SELECT max(id) AS n FROM keywords")["n"]
    before = db.q(kept, (last,))
    db.init()
    rows = seed()
    for en, *_ in WORDS:
        assert kw(en)["category"] == rows[en]["category"], en
    assert {kw(en)["category"] for en, *_ in WORDS} >= {"general", "military", "technological", "political", "energy-resources"}
    # Words of the owner go where their old category went
    assert [kw(f"Zebra {x}")["category"] for x in ("unit", "talks", "market")] == ["military", "diplomatic", "economic"]
    assert db.q(kept, (last,)) == before  # strength, Chinese and ignored phrases are untouched
    assert not kw("PLA")["enabled"] and not kw("Zebra market")["enabled"] and not kw("parachuting")["enabled"]  # off stays off
    assert all(kw(x)["enabled"] for x in ("hypersonic", "gallium", "cross-strait", "missile", "air show"))
    assert not db.q("SELECT 1 FROM keywords WHERE category = ANY(%s)", (list(OLD),))


def test_switched_on_words_are_in_the_starter_list():
    rows = seed()
    assert len(set(db.SWITCHED_ON)) == len(db.SWITCHED_ON)
    for en in db.SWITCHED_ON:
        assert en in rows and rows[en]["enabled"] == "true" and rows[en]["origin"] == "suggested", en


def test_a_word_switched_off_later_stays_off(old):
    db.init()
    db.q("UPDATE keywords SET enabled = false WHERE en = 'hypersonic'")
    db.init()
    assert not kw("hypersonic")["enabled"]


def test_new_words_arrive_once(old):
    word("Uranium", "铀矿", "weapons", 2, False)  # the owner had this one already
    db.init()
    new = {en: r for en, r in seed().items() if r["origin"] == "new sections"}
    got = {r["en"]: r for r in db.q("SELECT * FROM keywords WHERE origin = 'new sections'")}
    assert len(new) > 100 and set(got) == set(new) - {"uranium"}
    assert all((k["zh"], k["category"], k["weight"], k["enabled"], k["ignore"]) ==
               (new[en]["chinese"], new[en]["category"], int(new[en]["weight"]), new[en]["enabled"] == "true", new[en]["ignore"]) for en, k in got.items())
    mine = kw("Uranium")
    assert (mine["zh"], mine["category"], mine["weight"], mine["enabled"], mine["origin"]) == ("铀矿", "energy-resources", 2, False, "added")
    db.q("DELETE FROM keywords WHERE en = 'crude oil'")
    db.init()
    assert not kw("crude oil") and db.one("SELECT count(*) AS n FROM keywords WHERE origin = 'new sections'")["n"] == len(got) - 1


def test_a_category_of_the_owner_stays(old):
    db.q("INSERT INTO categories (key, name) VALUES ('space', 'Space')")
    word("Moon base", "", "space", 2)
    db.q("UPDATE keywords SET category = 'space' WHERE en = 'space station'")
    sid = story("space", ["Moon base"], "Moon base", tags=["pla", "scs", "industry"])
    db.init()
    assert list(config.CATEGORIES.items()) == [*config.STARTER_CATEGORIES.items(), ("space", "Space")]
    assert kw("Moon base")["category"] == kw("space station")["category"] == "space"
    assert get(sid) == ("space", ["military", "economic"])
    categories.add("Last one")
    assert list(config.CATEGORIES)[-2:] == ["space", "last-one"]


@pytest.mark.parametrize("key, name", [("mil2", "MILITARY"), ("military", "Navy matters"), ("military", "Military")])
def test_a_category_like_a_new_one_is_merged(old, key, name):
    db.q("INSERT INTO categories (key, name) VALUES (%s, %s)", (key, name))
    word("Zebra unit", "", key)
    sid, tagged = story(key, ["Zebra unit"]), story("industry", by=None, tags=[key, "pla"])
    db.init()
    assert config.CATEGORIES == config.STARTER_CATEGORIES and len(db.q("SELECT 1 FROM categories")) == 8
    assert kw("Zebra unit")["category"] == "military" and get(sid) == ("military", []) and get(tagged) == ("economic", ["military"])


def test_stories_are_sorted_again_unless_moved_by_hand(old):
    words = (["Taiwan independence"], "Beijing warns against Taiwan independence")
    sorted_by_words, by_hand = story("taiwan", *words), story("weapons", *words)
    checked, by_ai = story("taiwan", *words, by="page check"), story("taiwan", *words, by="claude-x")
    context = story("pla", ["PLA", "space station"], "Crew returns from the space station")
    diplomacy, no_words, not_sorted = story("diplomacy", ["PLA"]), story("pla"), story(None, by=None)
    tagged = story("taiwan", *words, tags=["pla", "weapons", "taiwan", "industry", "diplomacy"])
    db.init()
    assert get(sorted_by_words) == get(checked) == ("political", [])
    assert get(by_hand) == get(by_ai) == ("military", [])  # where their old category went
    assert get(context) == ("technological", [])           # the context keyword is in the headline
    assert get(diplomacy) == ("diplomatic", []) and get(no_words) == ("military", []) and get(not_sorted) == (None, [])
    assert get(tagged) == ("political", ["military", "economic", "diplomatic"])  # each once, and never the category itself


def test_summaries_and_weekly_reports_follow(old):
    words = (["Taiwan independence"], "Beijing warns against Taiwan independence")
    a, b, c, gone = story("taiwan", *words), story("taiwan", *words), story("weapons", ["PLA"]), 99999
    point = lambda category, *ids: {"category": category, "text": f"Text {ids}.", "story_ids": list(ids)}  # noqa: E731
    line = lambda category, *ids: {"category": category, "text": "T", "day": "2026-12-14", "ids": list(ids)}  # noqa: E731
    db.q("INSERT INTO summaries (day, state, brief, points) VALUES (%s, 'done', 'Brief.', %s)",
         (TODAY, json.dumps([point("taiwan", a), point("industry", gone), point("scs", c, a, b), point(None, a)])))
    report = {"brief": "B", "developments": [{**point("taiwan", a, b, c), "date": "2026-12-14"}, {**point("diplomacy"), "date": "2026-12-15"}], "connections": []}
    draft = {"after": 0, "batches": [[line("border", gone), line(None, a)], [line("taiwan", b)]], "developments": [point("exercises", c)]}
    db.q("INSERT INTO weekly (start, finish, state, report, draft) VALUES ('2026-12-14', '2026-12-20', 'writing', %s, %s), ('2026-12-07', '2026-12-13', 'queued', NULL, NULL)",
         (json.dumps(report), json.dumps(draft)))
    db.init()
    saved = db.one("SELECT * FROM summaries")
    assert saved["points"] == [point("political", a), point("economic", gone), point("political", c, a, b), point(None, a)]  # as most of their stories
    assert (saved["state"], saved["brief"]) == ("done", "Brief.")
    empty, w = db.q("SELECT * FROM weekly ORDER BY start")
    assert w["report"] == {**report, "developments": [{**report["developments"][0], "category": "political"}, {**report["developments"][1], "category": "diplomatic"}]}
    assert w["draft"] == {"after": 0, "batches": [[line("military", gone), line(None, a)], [line("political", b)]], "developments": [point("military", c)]}
    assert empty["report"] is None and empty["draft"] is None


def test_the_next_start_changes_nothing(old):
    db.q("INSERT INTO categories (key, name) VALUES ('space', 'Space')")
    story("taiwan", ["Taiwan independence"], tags=["pla", "space"])
    db.q("INSERT INTO summaries (day, points) VALUES (%s, %s)", (TODAY, json.dumps([{"category": "taiwan", "text": "One", "story_ids": [1]}])))
    db.init()
    assert db.one("SELECT value FROM settings WHERE key = 'category_set'")["value"] == "2"
    before = everything()
    db.init()
    assert everything() == before


def test_context_words_choose_the_category_but_collect_nothing(fresh):  # noqa: F811
    m = match.load_matcher()
    names = lambda ids: {m.kw[i]["en"] for i in ids}  # noqa: E731
    ids, strong = m.match("China sends crew to its space station", "The space station is run by China.", "en")
    assert names(ids) >= {"China", "space station"} and all(m.kw[i]["weight"] == 0 for i in ids)
    assert not strong and m.category(ids, "China sends crew to its space station") == "technological"
    title = "Chinese space station crew returns"
    ids, strong = m.match(title, "Officers of the PLA met the crew.", "en")
    assert strong and "PLA" in names(ids) and m.category(ids, title) == "technological"
    assert m.category(ids, "Crew returns") == "military"  # not in the headline, the strong word counts more
    assert m.category([i for i in ids if m.kw[i]["category"] == "general"], title) is None


def test_the_headline_is_checked_by_whole_words(fresh):  # noqa: F811
    ai = db.one("INSERT INTO keywords (en, zh, category, weight) VALUES ('AI', '人工智能测试', 'technological', 1) RETURNING id")["id"]
    ids = [kw("missile")["id"], ai]
    m = match.load_matcher()
    assert m.category(ids, "Taiwan buys air defence") == m.category(ids, "TAIWAN SAID NOTHING") == "military"  # one each, so the first
    assert m.category(ids, "Taiwan buys AI") == m.category(ids, "解放军人工智能测试") == "technological"
