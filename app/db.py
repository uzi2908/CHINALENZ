import collections
import csv
import json
import pathlib
import threading

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import clean, config, extract

ROOT = pathlib.Path(__file__).resolve().parent.parent
pool = ConnectionPool(config.DATABASE_URL, min_size=1, max_size=8, open=False,
                      kwargs={"row_factory": dict_row, "autocommit": True})

HTTP_ONLY = ["www.mod.gov.cn", "eng.mod.gov.cn", "eng.chinamil.com.cn", "military.people.com.cn", "www.china.org.cn",
             "photo.china.com.cn", "www.legaldaily.com.cn", "news.bandao.cn", "www.banyuetan.org"]


def q(sql, params=None):
    with pool.connection() as c:
        cur = c.execute(sql, params)
        return cur.fetchall() if cur.description else []


def one(sql, params=None):
    rows = q(sql, params)
    return rows[0] if rows else None



def setting(key, default):
    r = one("SELECT value FROM settings WHERE key = %s", (key,))
    return r["value"] if r else str(default)


def save_setting(key, value):
    q("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, str(value)))


_loading = threading.Lock()


def load_categories():
    """Take the current categories from the database. The web and worker processes each keep their own copy."""
    with _loading:  # so that a slow request cannot put an older list back
        found = {r["key"]: r["name"] for r in q("SELECT key, name FROM categories ORDER BY position, key")}
        if found:  # new dicts, because other threads may be reading the old ones
            config.CATEGORIES, config.KEYWORD_CATEGORIES = found, {**found, **config.GENERAL}


def init():
    """Create tables, and load the starter categories, keywords and sources into an empty database."""
    with pool.connection() as c, c.transaction():
        c.execute("SELECT pg_advisory_xact_lock(7001)")  # web and worker start together
        c.execute((ROOT / "app/schema.sql").read_text())
        if not c.execute("SELECT 1 FROM categories LIMIT 1").fetchone():  # never again later: one may have been removed
            for key, name in config.STARTER_CATEGORIES.items():
                c.execute("INSERT INTO categories (key, name) VALUES (%s, %s)", (key, name))
        if not c.execute("SELECT 1 FROM keywords LIMIT 1").fetchone():
            with open(ROOT / "seed/keywords.csv", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    c.execute("INSERT INTO keywords (en, zh, category, weight, enabled, origin, ignore) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                              (r["english"], r["chinese"], r["category"], int(r["weight"]), r["enabled"] == "true", r["origin"], r["ignore"]))
        upgrade(c)
        new_categories(c)
        # Starter sites, including any added in a later version
        for s in json.loads((ROOT / "seed/sources.json").read_text(encoding="utf-8")):
            if s["url"].startswith("rsshub:") and not config.RSSHUB_URL:
                continue
            c.execute("""INSERT INTO sources (name, url, kind, lang, headline_only, check_status, check_report)
                         VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (url) DO NOTHING""",
                      (s["name"], s["url"], s["kind"], s["lang"], s.get("headline_only", False),
                       s.get("check_status", "unchecked"),
                       json.dumps({"summary": s["note"]} if s.get("note") else {})))
    load_categories()


# The first eight categories, and where their contents go when nothing better is known
REPLACED = {"pla": "military", "exercises": "military", "weapons": "military", "taiwan": "military", "scs": "military", "border": "military",
            "diplomacy": "diplomatic", "industry": "economic"}
# Suggested keywords that were off at first and are useful with the new categories. A fixed list, so that one the owner switched off stays off
SWITCHED_ON = [
    "counterterrorism drill", "joint counterterrorism", "separatist forces", "cross-strait", "undersea cable", "external interference",
    "China-Pakistan Economic Corridor", "airfield construction", "border infrastructure", "Yarlung Tsangpo", "hypersonic", "anti-satellite",
    "reconnaissance satellite", "military satellite", "cyber espionage", "military AI", "Discipline Inspection Commission of the CMC",
    "military anti-corruption", "arms exports", "arms trade", "Chengdu Aircraft", "Shenyang Aircraft", "Xi'an Aircraft", "dual-use export controls",
    "Chinese military companies", "military-industrial complex", "counter-espionage", "dual-use", "export controls", "unreliable entity list",
    "espionage", "state secrets", "gallium", "antimony", "entity list"]


def new_categories(c):
    """Once: replace the first eight categories with the starters in config.py, add keywords for them, and sort everything again."""
    if c.execute("SELECT 1 FROM settings WHERE key = 'category_set'").fetchone():
        return
    from .match import Matcher  # here, because match.py imports this file

    # Categories the owner added stay, except one with the key or name of a new one: its contents go there
    names = {name.casefold(): key for key, name in config.STARTER_CATEGORIES.items()}
    own, to = [], dict(REPLACED)
    for r in c.execute("SELECT key, name FROM categories ORDER BY position, key").fetchall():
        if r["key"] in REPLACED:
            continue
        if r["name"].casefold() in names or r["key"] in config.STARTER_CATEGORIES:
            to[r["key"]] = names.get(r["name"].casefold(), r["key"])
        else:
            own.append(r["key"])
    known = [*config.STARTER_CATEGORIES, *own]
    c.execute("DELETE FROM categories WHERE key = ANY(%s)", (list(to),))
    for key, name in config.STARTER_CATEGORIES.items():
        c.execute("INSERT INTO categories (key, name) VALUES (%s, %s)", (key, name))
    c.execute("UPDATE categories SET position = array_position(%s::text[], key)", (known,))
    c.execute("SELECT setval(pg_get_serial_sequence('categories', 'position'), %s)", (len(known),))  # the next one added comes last

    # The starter keywords go where the starter list has them now. Those in the owner's own categories stay
    with open(ROOT / "seed/keywords.csv", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if r["category"] in (*config.STARTER_CATEGORIES, *config.GENERAL)]
    seed = {r["english"].lower(): r["category"] for r in rows}
    words = c.execute("SELECT * FROM keywords ORDER BY id").fetchall()
    before = {k["id"]: k for k in words}
    after = [{**k, "category": seed[k["en"].lower()] if k["category"] in (*REPLACED, *config.GENERAL) and k["en"].lower() in seed
              else to.get(k["category"], k["category"])} for k in words]
    with c.cursor() as cur:
        cur.executemany("UPDATE keywords SET category = %s WHERE id = %s",
                        [(k["category"], k["id"]) for k in after if k["category"] != before[k["id"]]["category"]])
        cur.executemany("""INSERT INTO keywords (en, zh, category, weight, enabled, origin, ignore) VALUES (%s,%s,%s,%s,%s,%s,%s)
                           ON CONFLICT (lower(en)) DO NOTHING""",
                        [(r["english"], r["chinese"], r["category"], int(r["weight"]), r["enabled"] == "true", r["origin"], r["ignore"])
                         for r in rows if r["origin"] == "new sections"])
    c.execute("UPDATE keywords SET enabled = true WHERE origin = 'suggested' AND en = ANY(%s)", (SWITCHED_ON,))

    # Stories still where the keywords had put them are sorted again. The others were moved by hand or by the AI step
    matcher, groups = Matcher([k for k in after if k["enabled"]]), {}
    for s in c.execute("""SELECT s.id, s.category, s.tags, s.classified_by, a.title, a.keyword_ids FROM stories s
                          LEFT JOIN (SELECT DISTINCT ON (story_id) story_id, title, keyword_ids FROM articles ORDER BY story_id, id) a ON a.story_id = s.id
                          WHERE s.category = ANY(%(to)s) OR s.tags && %(to)s""", {"to": list(to)}).fetchall():
        category = to.get(s["category"], s["category"])
        if s["category"] in REPLACED and s["classified_by"] in ("keywords", "page check") and s["title"] is not None:
            ids = [i for i in s["keyword_ids"] if i in matcher.kw]
            if s["category"] == first_sorting([before[i] for i in ids], s["title"]):
                category = matcher.category(ids, s["title"], known) or category
        tags = tuple(t for t in dict.fromkeys(to.get(t, t) for t in s["tags"]) if t != category)
        groups.setdefault((category, tags), []).append(s["id"])
    for (category, tags), ids in groups.items():
        c.execute("UPDATE stories SET category = %s, tags = %s WHERE id = ANY(%s)", (category, list(tags), ids))

    # Summaries and weekly reports follow their stories, so that they can be shown again without Groq
    now = {s["id"]: s["category"] for s in c.execute("SELECT id, category FROM stories WHERE category = ANY(%s)", (known,)).fetchall()}

    def moved(items):
        for x in items or []:
            if isinstance(x, dict) and x.get("category") in to:
                ids = x.get("story_ids") or x.get("ids")
                found = collections.Counter(now[i] for i in (ids if isinstance(ids, list) else []) if type(i) is int and i in now)
                x["category"] = found.most_common(1)[0][0] if found else to[x["category"]]

    for r in c.execute("SELECT day, points FROM summaries").fetchall():
        moved(r["points"])
        c.execute("UPDATE summaries SET points = %s WHERE day = %s", (json.dumps(r["points"]), r["day"]))
    for r in c.execute("SELECT start, report, draft FROM weekly").fetchall():
        for saved in filter(None, (r["report"], r["draft"])):
            for items in (saved.get("developments"), *saved.get("batches", [])):  # a draft also holds what is still to be read
                moved(items)
        c.execute("UPDATE weekly SET report = %s, draft = %s WHERE start = %s", (*(x and json.dumps(x) for x in (r["report"], r["draft"])), r["start"]))
    c.execute("INSERT INTO settings (key, value) VALUES ('category_set', '2')")


def first_sorting(words, title):
    """The category the first version chose, to recognise the stories the owner has moved."""
    score, low = {}, title.lower()
    for k in words:
        if k["category"] in config.GENERAL or not k["weight"]:
            continue
        hit = k["en"].lower() in low or (k["zh"] and k["zh"] in title)
        score[k["category"]] = score.get(k["category"], 0) + k["weight"] * (4 if hit else 1)
    return max(score, key=score.get) if score else "pla"


def upgrade(c):
    """Bring a database made by an earlier version up to date. Safe to repeat."""
    if c.execute("SELECT 1 FROM keywords WHERE ignore IS NULL LIMIT 1").fetchone():
        with open(ROOT / "seed/keywords.csv", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["ignore"]:
                    c.execute("UPDATE keywords SET ignore = %s WHERE ignore IS NULL AND lower(en) = lower(%s)", (r["ignore"], r["english"]))
        c.execute("UPDATE keywords SET ignore = '' WHERE ignore IS NULL")
        c.execute("UPDATE keywords SET enabled = true, weight = 2 WHERE en = 'PLAN' AND origin = 'suggested'")
        c.execute("UPDATE keywords SET enabled = false WHERE en = 'Special Representatives' AND origin = 'suggested'")
    # Xinhua's English home page lists old stories; its China page is current
    new = "https://english.news.cn/china/index.htm"
    c.execute("""UPDATE sources SET url = %s, name = 'Xinhua: China (English)', check_status = 'unchecked'
                 WHERE url = 'https://english.news.cn/' AND NOT EXISTS (SELECT 1 FROM sources WHERE url = %s)""", (new, new))
    c.execute("""INSERT INTO sources (name, url, kind, method, check_status, active, check_report)
                 VALUES ('GDELT news index', 'https://www.gdeltproject.org/', 'index', 'gdelt', 'ready', true, %s)
                 ON CONFLICT (url) DO NOTHING""",
              (json.dumps({"summary": "A free index of world news. It supplies headlines and links; each chosen page is then "
                                      "opened for its text. When a page cannot be opened, the headline and link are kept."}),))
    c.execute("UPDATE sources SET active = true WHERE check_status = 'ready' AND NOT paused AND NOT active")
    # Links were saved as https only. These sites open on http but not on https (checked 22 December 2026)
    c.execute(r"""UPDATE articles SET link = CASE WHEN split_part(url, '/', 3) = ANY(%s)
                    THEN regexp_replace(url, '^https:', 'http:') ELSE url END WHERE link IS NULL""", (HTTP_ONLY,))
    # Outlet names the first glossary did not have: those stories are translated again
    c.execute("""UPDATE articles SET title_en = NULL, body_en = NULL, translate_attempts = 0, translate_version = 2
                 WHERE translate_version = 1 AND translated_by IS NOT NULL
                   AND (title || body) ~ '解放军报|解放軍報|中国军网|国防部网|中国国防报|人民日报|人民日報|新华社|新華社|新华网|环球时报|環球時報|中国日报|光明日报|参考消息|央视|中国新闻社|中新社'""")
    # Website text such as menus is taken out of the articles already saved, and those are translated again
    done = c.execute("SELECT value FROM settings WHERE key = 'clean_version'").fetchone()
    saved = [] if done and int(done["value"]) >= clean.VERSION else c.execute("SELECT id, title, body FROM articles WHERE body <> ''").fetchall()
    if saved:
        for a in saved:
            if extract.junk(a["title"], a["body"]):  # dealt with below
                continue
            body = clean.clean(a["body"], a["title"])
            body = body if clean.enough(body) or len(a["body"]) < 60 else ""
            if body != "\n".join(x for x in (" ".join(y.split()) for y in a["body"].split("\n")) if x):
                c.execute("UPDATE articles SET body = %s, body_en = NULL, translate_attempts = 0 WHERE id = %s", (body, a["id"]))
        c.execute("INSERT INTO settings (key, value) VALUES ('clean_version', %s) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                  (str(clean.VERSION),))
    # Pages with only menu text leave the report. A story the user brings back keeps the mark, so it is not moved again
    for s in c.execute("""SELECT s.id, json_agg(json_build_array(a.title, a.body)) AS pages FROM stories s JOIN articles a ON a.story_id = s.id
                          WHERE s.status IN ('relevant', 'pending', 'needs_review') AND s.classified_by IS DISTINCT FROM 'page check'
                          GROUP BY s.id HAVING max(length(a.body)) < 600""").fetchall():
        if all(extract.junk(t, b) for t, b in s["pages"]):
            c.execute("""UPDATE stories SET status = 'rejected', classified_by = 'page check',
                         reason = 'The page held only menu text, not an article.' WHERE id = %s""", (s["id"],))
