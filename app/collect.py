"""The daily run: visit active sources, save new articles, and group duplicates into stories."""
import datetime as dt
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from . import clean, config, db, extract, gdelt
from .fetch import Disallowed, FetchError, Fetcher, dedupe_key
from .match import Duplicates, clean_title, load_matcher, numbers, signature, text_hash
from .sitecheck import _newest, ai_objection, list_items

log = logging.getLogger("collect")


def oldest_day(choice, last_ok=None):
    """The first day to take articles from. last_ok is when this source was last read, for "since the last run"."""
    today = dt.date.today()
    if choice == config.LAST_RUN:
        if last_ok:  # one day more, because sites often give a date without a time
            return min(today, last_ok.astimezone().date()) - dt.timedelta(days=1)
        choice = config.MAX_AGE_DAYS
    return today - dt.timedelta(days=int(choice))


def tidy(a):
    """Take website text out of the article. When no real text is left, the headline and link are still kept."""
    body = clean.clean(a["body"], a["title"], a.get("links", ()))
    a["body"] = body if clean.enough(body) else ""


def counts():
    return {"links": 0, "new": 0, "duplicates": 0, "matched": 0, "old": 0, "undated": 0, "errors": 0}


class Run:
    def __init__(self):
        # Each source has its own first day, so one that could not be reached last time still catches up
        age = db.setting("max_age", config.MAX_AGE_DAYS)
        self.oldest = {s["id"]: oldest_day(age, s["last_ok_at"]) for s in db.q("SELECT id, last_ok_at FROM sources WHERE active")}
        self.per_source = int(db.setting("max_per_source", config.MAX_NEW_PER_SOURCE))
        # Look for duplicates at least as far back as articles are taken from
        days = max(10, *((dt.date.today() - d).days + 3 for d in self.oldest.values()))
        self.matcher, self.dups, self.lock = load_matcher(), Duplicates(days), threading.Lock()

    def mark(self, key, outcome, published=None):
        db.q("""INSERT INTO links (url, outcome, published) VALUES (%s, %s, %s) ON CONFLICT (url) DO UPDATE
                SET outcome = excluded.outcome, published = excluded.published, last_try = now(),
                    attempts = CASE WHEN excluded.outcome = 'old' THEN 0 ELSE links.attempts + 1 END""", (key, outcome, published))

    def out_of_range(self, key, date, n, oldest):
        """Leave out articles that are too old, and those without a date, which could be years old."""
        if date and date >= oldest:
            return False
        why = "old" if date else "undated"
        self.mark(key, why, date)
        with self.lock:
            n[why] += 1
        return True

    def source(self, s):
        """Collect one source. Returns counts for the run report."""
        n, oldest = counts(), self.oldest[s["id"]]
        n["since"] = str(oldest)
        f = Fetcher()
        try:
            items = list_items(f, s)
            n["links"] = len(items)
            if not items:
                raise FetchError("No article links were found; the site may have changed")
            keys = {dedupe_key(i["url"]): i for i in items}
            skip = {r["url"] for r in db.q("""SELECT url FROM links WHERE url = ANY(%s)
                        AND (outcome IN ('saved', 'undated', 'disallowed') OR (outcome = 'old' AND published < %s)
                             OR (outcome <> 'old' AND attempts >= 3))""", (list(keys), oldest))}
            fresh = _newest([{**i, "key": k} for k, i in keys.items() if k not in skip])
            tried = 0
            for i in fresh:
                if i["date"] and self.out_of_range(i["key"], i["date"], n, oldest):
                    continue
                if tried >= self.per_source:
                    break
                tried += 1
                self.item(f, s, i, n, oldest)
            if tried and n["errors"] == tried:
                raise FetchError("Every new article failed to open")
            db.q("UPDATE sources SET last_ok_at = now(), last_error = NULL, fail_count = 0 WHERE id = %s", (s["id"],))
        except Exception as e:
            if not isinstance(e, FetchError):
                log.exception("source %s", s["name"])
            n["failed"] = (str(e) if isinstance(e, FetchError) else f"Unexpected error: {type(e).__name__}")[:300]
            db.q("UPDATE sources SET last_error = %s, fail_count = fail_count + 1 WHERE id = %s", (n["failed"], s["id"]))
        finally:
            f.close()
        return n

    def gdelt(self, index):
        """Read GDELT's new files, open the promising pages, and keep the headline when a page will not open."""
        n, oldest = counts(), self.oldest[index["id"]]
        n["since"] = str(oldest)
        try:
            found, cursor = gdelt.links(self.matcher, index["cursor"])
            n["links"] = len(found)
            known = db.q("SELECT * FROM sources WHERE method IS DISTINCT FROM 'gdelt'")
            sites = {}
            for s in known:  # a site already in the list keeps its own name, type and settings
                sites.setdefault(extract.site_of(urlsplit(s["url"]).hostname), s)
            skip = {r["url"] for r in db.q("SELECT url FROM links WHERE url = ANY(%s) AND outcome <> 'error' "
                                          "AND NOT (outcome = 'old' AND coalesce(published >= %s, true))", ([i["key"] for i in found], oldest))}
            by_host, opened = {}, 0
            for i in found:
                s = sites.get(extract.site_of(i["host"]))
                if i["key"] in skip or (s and s["paused"]):
                    continue
                if i["date"] and self.out_of_range(i["key"], i["date"], n, oldest):
                    continue
                i["open"] = opened < config.GDELT_MAX_PAGES and not (s and s["headline_only"])
                if not i["open"] and not i["matched"]:
                    continue
                opened += i["open"]
                i["outlet"] = None if s else i["host"]
                by_host.setdefault(i["host"], []).append((s or index, i))
            with ThreadPoolExecutor(6) as ex:
                list(ex.map(lambda items: self.gdelt_host(items, n, oldest), by_host.values()))
            db.q("UPDATE sources SET cursor = %s, last_ok_at = now(), last_error = NULL, fail_count = 0 WHERE id = %s", (cursor, index["id"]))
        except Exception as e:
            if not isinstance(e, FetchError):
                log.exception("gdelt")
            n["failed"] = (str(e) if isinstance(e, FetchError) else f"Unexpected error: {type(e).__name__}")[:300]
            db.q("UPDATE sources SET last_error = %s, fail_count = fail_count + 1 WHERE id = %s", (n["failed"], index["id"]))
        return n

    def gdelt_host(self, items, n, oldest):
        f, failures = Fetcher(), 0
        try:
            for s, i in items:
                a = None
                if i["open"] and failures < 3:  # a site that refuses three times is left alone until the next run
                    try:
                        page = f.get(i["url"])
                        if not ai_objection(f.robots(page.url)["text"]):
                            a = extract.article(page)
                            if len(a["body"]) < 60:
                                a = None
                    except Exception as e:
                        log.info("%s: %s", i["url"], e)
                        failures += not isinstance(e, Disallowed)
                        with self.lock:
                            n["errors"] += not isinstance(e, Disallowed)
                if a is None:
                    if not i["matched"]:
                        self.mark(i["key"], "empty")
                        continue
                    # The page could not be read, so the day GDELT saw it is the best date there is
                    a = {"title": i["title"], "body": "", "date": i["date"] or i.get("seen")}
                a["title"], a["date"] = clean_title(a["title"] or i["title"]), a["date"] or i["date"]
                if extract.junk(a["title"], a["body"]):
                    self.mark(i["key"], "empty")
                    continue
                if not a["title"]:
                    self.mark(i["key"], "empty")
                    continue
                tidy(a)
                if self.out_of_range(i["key"], a["date"], n, oldest):
                    continue
                with self.lock:
                    is_dup, matched = self.save(s, i, a)
                    n["new"] += 1
                    n["duplicates"] += is_dup
                    n["matched"] += matched
        finally:
            f.close()

    def item(self, f, s, i, n, oldest):
        if s["headline_only"]:
            a = {"title": i["title"], "body": "", "date": i["date"]}
        elif i.get("body"):  # RSSHub already supplies the text
            a = {"title": i["title"], "body": i["body"], "date": i["date"]}
        else:
            try:
                a = extract.article(f.get(i["url"], browser=s["needs_browser"]), s)
            except Disallowed:
                return self.mark(i["key"], "disallowed")
            except Exception as e:  # one broken page must not stop the source
                log.info("%s: %s", i["url"], e)
                n["errors"] += 1
                return self.mark(i["key"], "error")
        a["title"] = clean_title(a["title"] or i["title"])
        a["date"] = a["date"] or i["date"]
        if not a["title"] or (not s["headline_only"] and len(a["body"]) < 60) or extract.junk(a["title"], a["body"]):
            return self.mark(i["key"], "empty")
        tidy(a)
        if self.out_of_range(i["key"], a["date"], n, oldest):
            return
        with self.lock:
            is_dup, matched = self.save(s, i, a)
        n["new"] += 1
        n["duplicates"] += is_dup
        n["matched"] += matched

    def save(self, s, i, a):
        lang = extract.language(a["body"] or a["title"])
        ids, strong = self.matcher.match(a["title"], a["body"], lang)
        digest, sig, nums = text_hash(a["title"], a["body"]), signature(a["body"], lang), numbers(a["body"])
        day = a["date"] or dt.date.today()
        story = self.dups.find(digest, sig, nums) or self.dups.same_event(a["title"], day)
        with db.pool.connection() as c, c.transaction():
            is_dup = story is not None
            if not is_dup:
                story = c.execute("INSERT INTO stories (status, published_on) VALUES (%s, %s) RETURNING id",
                                  ("pending" if strong else "unmatched", a["date"])).fetchone()["id"]
            elif strong:
                c.execute("UPDATE stories SET status = 'pending' WHERE id = %s AND status = 'unmatched'", (story,))
            row = c.execute("""INSERT INTO articles (story_id, source_id, url, title, body, lang, published_on,
                                 text_hash, minhash, numbers, keyword_ids, outlet, link)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (url) DO NOTHING RETURNING id""",
                            (story, s["id"], i["key"], a["title"], a["body"], lang, a["date"], digest,
                             self.dups.dump(sig) if sig else None, nums, ids, i.get("outlet"), i.get("url"))).fetchone()
            if not row and not is_dup:
                c.execute("DELETE FROM stories WHERE id = %s", (story,))
            c.execute("""INSERT INTO links (url, outcome) VALUES (%s, 'saved') ON CONFLICT (url) DO UPDATE
                         SET outcome = 'saved', last_try = now()""", (i["key"],))
        if row:
            self.dups.add_title(story, a["title"], day)
            if sig:
                self.dups.add(row["id"], story, sig, nums)
        return is_dup, strong


def run(run_id):
    db.q("UPDATE runs SET state = 'running', started_at = now() WHERE id = %s", (run_id,))
    try:
        sources = db.q("SELECT * FROM sources WHERE active AND method IS DISTINCT FROM 'gdelt' ORDER BY id")
        index = db.one("SELECT * FROM sources WHERE active AND method = 'gdelt'") if config.GDELT_HOURS else None
        r = Run()
        db.q("UPDATE runs SET since = %s WHERE id = %s", (max(r.oldest.values(), default=None), run_id))
        with ThreadPoolExecutor(6) as ex:
            results = list(ex.map(r.source, sources))
        stats = {s["name"]: n for s, n in zip(sources, results)}
        db.q("UPDATE runs SET stats = %s WHERE id = %s", (json.dumps(stats), run_id))
        if index:  # last, so that pages collected directly are not opened twice
            stats[index["name"]] = r.gdelt(index)
        db.q("UPDATE runs SET state = 'done', finished_at = now(), stats = %s WHERE id = %s", (json.dumps(stats), run_id))
    except Exception as e:
        log.exception("run %s", run_id)
        db.q("UPDATE runs SET state = 'failed', finished_at = now(), error = %s WHERE id = %s", (f"{type(e).__name__}: {e}"[:500], run_id))
