"""Decide whether a website can be scraped, and how, by trying it on real articles."""
import datetime as dt
import json
import logging
import re

from lxml import etree

from . import clean, db, extract, gdelt, model, rsshub
from .fetch import Disallowed, FetchError, Fetcher

log = logging.getLogger("sitecheck")


def _newest(items):
    today = dt.date.today()
    return sorted(items, key=lambda i: i["date"] or today - dt.timedelta(days=3), reverse=True)


def sitemap_items(f, page):
    urls = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", f.robots(page.url)["text"])[:3]
    out = []
    for u in urls:
        try:
            root = etree.fromstring(f.get(u).content, etree.XMLParser(resolve_entities=False, no_network=True, recover=True))
            for node in root if root is not None else []:
                loc = node.findtext("{*}loc")
                if loc and extract._looks_like_article(loc):
                    d = extract.date_in_url(loc)
                    last = (node.findtext("{*}lastmod") or "")[:10]
                    try:
                        d = d or dt.date.fromisoformat(last)
                    except ValueError:
                        pass
                    out.append({"url": loc.strip(), "title": "", "date": d})
        except (FetchError, etree.XMLSyntaxError):
            continue
        if out:
            return u, out
    return None, []


def discover(f, page, source, browser=False):
    """Return (method, feed address, items) for the first approach that lists enough articles."""
    if extract.is_feed(page):
        return "feed", page.url, extract.feed_items(page.content)
    links = extract.page_links(page, source.get("link_regex"))
    if len(links) >= 5:
        return "page", None, links
    for u in extract.find_feeds(page):
        try:
            items = extract.feed_items(f.get(u).content)
        except FetchError:
            continue
        if len(items) >= 3:
            return "feed", u, items
    u, items = sitemap_items(f, page)
    if len(items) >= 3:
        return "sitemap", u, items
    return "page", None, links


def list_items(f, source):
    """Used by the daily run: list article links with the approach the checker chose."""
    if source["url"].startswith("rsshub:"):
        return rsshub.items(f, source["url"])
    method = source["method"]
    if method == "feed":
        return extract.feed_items(f.get(source["feed_url"] or source["url"]).content)
    if method == "sitemap":
        return sitemap_items(f, f.get(source["url"]))[1]
    return extract.page_links(f.get(source["url"], browser=source["needs_browser"]), source["link_regex"])


def try_articles(f, items, source, browser=False):
    samples = []
    for it in _newest(items)[:3]:
        s = {"url": it["url"], "ok": False}
        try:
            a = extract.article(f.get(it["url"], browser=browser), source)
            date = a["date"] or it["date"]
            a["body"] = clean.clean(a["body"], a["title"], a["links"])
            s.update(title=a["title"][:200], date=str(date or ""), characters=len(a["body"]), excerpt=a["body"][:240],
                     ok=bool(a["title"] and date and len(a["body"]) >= 200))
        except FetchError as e:
            s["error"] = str(e)
        samples.append(s)
    return samples


def ai_objection(robots_text):
    """Publishers who bar AI crawlers or AI use: keep to headline and link, with no AI processing."""
    t = robots_text.lower()
    if re.search(r"content-signal:.*(ai-input\s*=\s*no|ai-train\s*=\s*no)", t):
        return True
    agent, named = False, False
    for line in t.splitlines():
        line = line.split("#")[0].strip()
        if line.startswith("user-agent:"):
            name = line.split(":", 1)[1].strip()
            agent = (agent and named) or name in ("claudebot", "anthropic-ai", "claude-user", "claude-web", "gptbot")
            named = True
        elif line:
            named = False
            if agent and re.fullmatch(r"disallow:\s*/", line):
                return True
    return False


def check(source, f):
    """Test one source. Returns the columns to store."""
    steps, out = [], {"needs_browser": False, "link_regex": None, "title_css": None, "date_css": None, "body_css": None}

    def done(status, summary, samples=()):
        return {**out, "check_status": status,
                "check_report": {"summary": summary, "steps": steps, "samples": list(samples)}}

    try:
        page = f.get(source["url"])
    except Disallowed:
        return done("not_allowed", "The site's robots.txt does not allow this page to be collected.")
    except FetchError as e:
        return done("blocked", f"The page could not be opened from this server: {e}. The site may block this "
                               "server's network, or it may be down.")
    steps.append("Page opened, and robots.txt allows it")
    if ai_objection(f.robots(page.url)["text"]):
        out["headline_only"] = True
    headline_only = source["headline_only"] or out.get("headline_only")

    method, feed, items = discover(f, page, source)
    out.update(method=method, feed_url=feed)
    steps.append(f"Found {len(items)} article links using the {method}")
    if headline_only:
        named = [i for i in items if i["title"]]
        if len(named) >= 3:
            return done("ready", "Headlines and links only: the site restricts AI use, so article text is not "
                                 "collected or sent to the AI step.",
                        [{"url": i["url"], "title": i["title"], "date": str(i["date"] or ""), "ok": True} for i in _newest(named)[:3]])
        return done("failed", "The site restricts AI use and no headline list was found.")

    samples = try_articles(f, items, source)
    good = sum(s["ok"] for s in samples)
    steps.append(f"Read {good} of {len(samples)} sample articles")
    if good >= 2:
        return done("ready", f"{good} of {len(samples)} sample articles gave a clean title, date and text.", samples)

    # Second try: a real browser, for sites that build their pages with JavaScript
    try:
        bpage = f.get(source["url"], browser=True)
        bitems = extract.page_links(bpage)
        bsamples = try_articles(f, bitems, source, browser=True)
        bgood = sum(s["ok"] for s in bsamples)
        steps.append(f"With a browser: {len(bitems)} links, {bgood} of {len(bsamples)} sample articles read")
        if bgood >= 2:
            out.update(needs_browser=True, method="page", feed_url=None)
            return done("ready", "Works with the slower browser method, because the site is built with JavaScript.", bsamples)
    except FetchError as e:
        steps.append(f"Browser test not completed: {e}")

    # Third try: the AI step studies the site and its rules are tested on the same samples
    if model.enabled() and items:
        try:
            target = _newest(items)[0]["url"]
            sample_html = extract.parse(f.get(target))[0]
            rules = model.propose_rules(page.url, [i["url"] for i in items], target, sample_html)
            re.compile(rules["link_regex"])
            trial = {**source, **rules}
            asamples = try_articles(f, extract.page_links(page, rules["link_regex"] or None), trial)
            agood = sum(s["ok"] for s in asamples)
            steps.append(f"AI-proposed rules: {agood} of {len(asamples)} sample articles read")
            if agood >= 2:
                out.update({k: v or None for k, v in rules.items()}, method="page", feed_url=None)
                return done("ready", "Works with extraction rules proposed by the AI step.", asamples)
        except Exception as e:  # any failure here just means this attempt did not help
            steps.append(f"AI-proposed rules did not work: {type(e).__name__}")
    if not items:
        return done("failed", "The page opened, but no article links were found. Try the address of a news section.")
    return done("failed", "Article links were found, but the articles could not be read cleanly.", samples)


def run_check(source_id):
    source = db.one("SELECT * FROM sources WHERE id = %s", (source_id,))
    f = Fetcher()
    try:
        r = (gdelt.check() if source["method"] == "gdelt" else
             rsshub.check(source, f) if source["url"].startswith("rsshub:") else check(source, f))
    except Exception as e:
        log.exception("check of %s", source["url"])
        r = {"check_status": "failed", "check_report": {"summary": f"The check stopped with an error: {type(e).__name__}"}}
    finally:
        f.close()
    r["check_report"] = json.dumps(r["check_report"])
    if r["check_status"] == "ready":
        r["active"] = not source["paused"]
    else:
        # A failed re-test must not wipe rules that worked before
        r = {k: v for k, v in r.items() if k in ("check_status", "check_report")}
        if source["active"] and r["check_status"] != "not_allowed":
            r["check_status"] = "failing"
        if r["check_status"] == "not_allowed":
            r["active"] = False
    cols = ", ".join(f"{k} = %({k})s" for k in r)
    db.q(f"UPDATE sources SET {cols}, checked_at = now() WHERE id = %(id)s", {**r, "id": source_id})
