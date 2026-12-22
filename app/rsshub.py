"""Your own copy of RSSHub: ready-made readers that turn some websites into feeds, usually with the article text.

A source address such as rsshub:/huanqiu/news/mil names a route from docs.rsshub.app."""
import re
import time
from urllib.parse import urlsplit

import feedparser
import httpx
from lxml import html as lx

from . import config, extract
from .fetch import FetchError


def address(text):
    """Turn 'rsshub:/route', 'rsshub://route' or an address on rsshub.app into rsshub:/route. None for anything else."""
    m = re.match(r"(?:rsshub:/*|https?://rsshub\.app/)([\w\-./%:]+)$", text.strip(), re.I)
    if not m or ".." in m.group(1) or m.group(1).startswith("/"):
        return None
    return "rsshub:/" + m.group(1)


def _get(route):
    if not config.RSSHUB_URL:
        raise FetchError("RSSHub is not set up (RSSHUB_URL is empty)")
    for attempt in range(8):
        try:
            r = httpx.get(config.RSSHUB_URL + route, timeout=120, trust_env=False)
            break
        except httpx.ConnectError:  # it takes a few seconds to start
            if attempt == 7:
                raise FetchError("RSSHub is not running")
            time.sleep(5)
        except httpx.HTTPError as e:
            raise FetchError(f"RSSHub did not answer: {type(e).__name__}")
    if r.status_code != 200:
        raise FetchError(f"RSSHub could not read the site (HTTP {r.status_code})")
    return r.content


def items(f, source_url):
    """Articles from a route, leaving out pages whose own site does not allow collection."""
    content = _get(source_url.removeprefix("rsshub:"))
    listed = {i["url"]: i for i in extract.feed_items(content)}
    for e in feedparser.parse(content).entries:
        raw = (e.get("content") or [{}])[0].get("value") or e.get("summary") or ""
        if e.get("link") in listed and raw.strip():
            tree = lx.fromstring(f"<div>{raw}</div>")
            for b in tree.iter("p", "br", "div", "li", "h1", "h2", "h3"):
                b.tail = "\n" + (b.tail or "")
            text = re.sub(r"[ \t\xa0\u3000]*\n\s*", "\n", tree.text_content()).strip()
            if len(text) >= 100:
                listed[e.link]["body"] = text
    out = []
    for i in listed.values():
        if urlsplit(i["url"]).scheme in ("http", "https") and \
                f.robots(i["url"])["parser"].can_fetch(i["url"], config.USER_AGENT_TOKEN):
            i["date"] = i["date"] or extract.date_in_url(i["url"])
            out.append(i)
    return out


def check(source, f):
    from .sitecheck import ai_objection
    try:
        found = items(f, source["url"])
    except FetchError as e:
        return {"check_status": "blocked", "check_report": {"summary": f"{e}."}}
    named = [i for i in found if i["title"]]
    if not named:
        return {"check_status": "failed", "check_report": {"summary": "RSSHub answered, but listed no articles that may be collected."}}
    samples = [{"url": i["url"], "title": i["title"], "date": str(i["date"] or ""), "excerpt": i.get("body", "")[:240],
                "characters": len(i.get("body", "")), "ok": True} for i in named[:3]]
    full = sum("body" in i for i in named)
    out = {"check_status": "ready", "method": "feed", "check_report": {
        "summary": f"RSSHub listed {len(named)} articles, {full} of them with text.", "samples": samples}}
    if ai_objection(f.robots(named[0]["url"])["text"]):
        out["headline_only"] = True
    return out
