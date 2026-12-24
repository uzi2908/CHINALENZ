"""Creating, renaming and removing categories."""
import json
import re
import unicodedata
from contextlib import contextmanager

from . import config, db


class Refused(Exception):
    """Nothing was changed. The text is shown on the page."""


GONE = "Nothing was changed: that category no longer exists."


@contextmanager
def changing():
    """One change at a time, all of it or nothing. Pages can still read the list meanwhile."""
    with db.pool.connection() as c, c.transaction():
        c.execute("LOCK TABLE categories IN SHARE ROW EXCLUSIVE MODE")
        yield c, {r["key"]: r["name"] for r in c.execute("SELECT key, name FROM categories ORDER BY position, key")}
    db.load_categories()


def same(name):
    return unicodedata.normalize("NFKC", name).casefold()


def checked(name, others):
    if not re.search(r"\w", name) or len(name) > 60:
        raise Refused("Nothing was saved: a category name needs 1 to 60 characters.")
    for other in [*others, *config.GENERAL.values()]:
        if same(name) == same(other):
            raise Refused(f'Nothing was saved: there is already a category called "{other}".')
    return name


def new_key(name, taken):
    """A short plain key for addresses, file names and the CSV export. It stays the same when the name changes."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    base = re.sub(r"[^a-z0-9]+", "-", plain)[:30].strip("-") or "category"
    key, n = base, 1
    while key in taken or key in config.GENERAL or key == "none":  # the exports use "none" for stories without a category
        n += 1
        key = f"{base}-{n}"
    return key


def add(name):
    with changing() as (c, now):
        key = new_key(checked(name, now.values()), now)
        c.execute("INSERT INTO categories (key, name) VALUES (%s, %s)", (key, name))
    return key


def rename(key, name):
    with changing() as (c, now):
        if key not in now:
            raise Refused(GONE)
        checked(name, [n for k, n in now.items() if k != key])
        c.execute("UPDATE categories SET name = %s WHERE key = %s", (name, key))


def held():
    """How many keywords and stories each category holds, and how many stories only list it as a second category."""
    out = {}
    for what, sql in (("keywords", "SELECT category AS key, count(*) AS n FROM keywords GROUP BY 1"),
                      ("stories", "SELECT category AS key, count(*) AS n FROM stories GROUP BY 1"),
                      ("tags", "SELECT t AS key, count(DISTINCT id) AS n FROM stories, unnest(tags) t WHERE t IS DISTINCT FROM category GROUP BY 1")):
        for r in db.q(sql):
            out.setdefault(r["key"], {"keywords": 0, "stories": 0, "tags": 0})[what] = r["n"]
    return out


def remove(key, to):
    """Move everything to another category, then remove this one. Returns its name and the other's, and what moved."""
    with changing() as (c, now):
        if key not in now:
            raise Refused(GONE)
        if len(now) == 1:
            raise Refused("Nothing was changed: the last category cannot be removed.")
        if to == key or to not in now:
            raise Refused("Nothing was changed: choose the category that takes over.")
        p = {"key": key, "to": to, "has": json.dumps([{"category": key}])}
        keywords = c.execute("UPDATE keywords SET category = %(to)s WHERE category = %(key)s", p).rowcount
        stories = c.execute("SELECT count(*) AS n FROM stories WHERE category = %(key)s", p).fetchone()["n"]
        # A story never lists its own category, or the same one twice, as a second category
        c.execute("""UPDATE stories s SET category = CASE WHEN category = %(key)s THEN %(to)s ELSE category END,
                       tags = ARRAY(SELECT t FROM unnest(array_replace(s.tags, %(key)s, %(to)s)) WITH ORDINALITY x(t, n)
                                    WHERE t IS DISTINCT FROM CASE WHEN s.category = %(key)s THEN %(to)s ELSE s.category END
                                    GROUP BY t ORDER BY min(n))
                     WHERE category = %(key)s OR %(key)s = ANY(tags)""", p)
        for r in c.execute("SELECT day, points FROM summaries WHERE points @> %(has)s FOR UPDATE", p).fetchall():
            c.execute("UPDATE summaries SET points = %s WHERE day = %s", (json.dumps(moved(r["points"], key, to)), r["day"]))
        for r in c.execute("SELECT start, report FROM weekly WHERE report->'developments' @> %(has)s FOR UPDATE", p).fetchall():
            report = {**r["report"], "developments": moved(r["report"]["developments"], key, to)}
            c.execute("UPDATE weekly SET report = %s WHERE start = %s", (json.dumps(report), r["start"]))
        c.execute("DELETE FROM categories WHERE key = %(key)s", p)
    return now[key], now[to], keywords, stories


def moved(items, key, to):
    return [{**i, "category": to} if isinstance(i, dict) and i.get("category") == key else i for i in items]
