"""Find article links on a page or feed, and pull title, date and text out of an article."""
import datetime as dt
import json
import logging
import re
from urllib.parse import urljoin, urlsplit

import feedparser
import trafilatura
from lxml import html as lx

from .fetch import FetchError, clean_url, dedupe_key

logging.getLogger("trafilatura").setLevel(logging.CRITICAL)
_SKIP = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|pdf|mp4|mp3|zip|css|js|xml|json|apk)$"
                   r"|/(tag|tags|search|login|about|contact|video|videos|photo|photos|index)([/.]|$)", re.I)
_DATE = re.compile(r"(?<!\d)(20\d\d)[-/_.]?(0[1-9]|1[0-2])[-/_.]?(0[1-9]|[12]\d|3[01])(?!\d)")
_MONTH = re.compile(r"/20\d\d[-/]?(0[1-9]|1[0-2])/")


def is_feed(page):
    head = page.content[:600].lstrip().lower()
    return b"<rss" in head or b"<feed" in head or b"<rdf" in head


def feed_items(content):
    out = []
    for e in feedparser.parse(content).entries:
        t = e.get("published_parsed") or e.get("updated_parsed")
        if e.get("link"):
            out.append({"url": e.link, "title": re.sub(r"<[^>]+>", "", e.get("title", "")).strip(),
                        "date": dt.date(*t[:3]) if t else None})
    return out


def parse(page):
    # Let lxml read the declared encoding; many Chinese sites are not UTF-8 in the header.
    m = re.search(r"charset=([\w-]+)", page.content_type, re.I) or re.search(rb"charset=[\"']?([\w-]+)", page.content[:3000], re.I)
    enc = m.group(1) if m else "utf-8"
    enc = enc.decode() if isinstance(enc, bytes) else enc
    enc = "gb18030" if enc.lower() in ("gb2312", "gbk") else enc
    try:
        text = page.content.decode(enc, "replace")
    except LookupError:
        text = page.content.decode("utf-8", "replace")
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    if not text.strip():
        raise FetchError("The page is empty")
    return text, lx.fromstring(text)


def site_of(host):
    parts = (host or "").split(".")
    keep = 3 if len(parts) > 2 and parts[-2] in ("com", "gov", "org", "net", "edu", "co", "mil") else 2
    return ".".join(parts[-keep:])


def date_in_url(url):
    m = _DATE.search(urlsplit(url).path)
    if m:
        try:
            return dt.date(*map(int, m.groups()))
        except ValueError:
            pass


def _looks_like_article(url):
    path = urlsplit(url).path
    if path.count("/") < 1 or path.endswith("/") and not re.search(r"\d{4,}", path):
        return False
    return bool(_DATE.search(path) or _MONTH.search(path) or re.search(r"\d{5,}", path)
                or re.search(r"/[a-z0-9]+(-[a-z0-9]+){3,}", path))


def page_links(page, link_regex=None):
    _, tree = parse(page)
    base = tree.xpath("string(//base/@href)")
    base = urljoin(page.url, base) if base else page.url
    site, found = site_of(urlsplit(page.url).hostname), {}
    pattern = re.compile(link_regex) if link_regex else None
    for a in tree.xpath("//a[@href]"):
        try:
            url = clean_url(urljoin(base, a.get("href").strip()))
        except (FetchError, ValueError):
            continue
        if site_of(urlsplit(url).hostname) != site or _SKIP.search(urlsplit(url).path):
            continue
        if not (pattern.search(url) if pattern else _looks_like_article(url)):
            continue
        title = " ".join((a.get("title") or a.text_content() or "").split())
        item = found.setdefault(dedupe_key(url), {"url": url, "title": "", "date": date_in_url(url)})
        if len(title) > len(item["title"]):
            item["title"] = title
    return list(found.values())


def find_feeds(page):
    _, tree = parse(page)
    return [urljoin(page.url, h) for h in tree.xpath(
        "//link[@rel='alternate' and (contains(@type,'rss') or contains(@type,'atom'))]/@href")][:5]


def _css(tree, selector):
    if not selector:
        return ""
    try:
        return "\n".join(" ".join(e.text_content().split()) for e in tree.cssselect(selector)).strip()
    except Exception:  # an invalid proposed selector simply matches nothing
        return ""


def article(page, source=None):
    source = source or {}
    text, tree = parse(page)
    raw = trafilatura.extract(text, output_format="json", with_metadata=True, url=page.url, include_comments=False)
    d = json.loads(raw) if raw else {}
    body = _css(tree, source.get("body_css")) or d.get("text") or ""
    title = _css(tree, source.get("title_css")).split("\n")[0] or d.get("title") or ""
    date = None
    m = _DATE.search(_css(tree, source.get("date_css")).replace("年", "-").replace("月", "-").replace("日", ""))
    try:
        if m:
            date = dt.date(*map(int, m.groups()))
        elif date_in_url(page.url):
            date = date_in_url(page.url)
        elif d.get("date"):
            date = dt.date.fromisoformat(d["date"][:10])
    except ValueError:
        pass
    if date and date > dt.date.today() + dt.timedelta(days=1):
        date = None
    return {"title": " ".join(title.split()), "body": body.strip(), "date": date,
            "links": [a.text_content() for a in tree.iter("a")]}


def language(text):
    han = len(re.findall(r"[\u4e00-\u9fff]", text))
    return "zh" if han > 0.15 * max(1, len(re.sub(r"\s", "", text))) else "en"


# Names of outlets. A page with only this as its headline is a front page or a broken article
_OUTLETS = {"解放军报", "中国军网", "国防部网", "中国国防报", "人民日报", "人民网", "新华社", "新华网", "环球时报", "环球网", "中国日报", "光明日报",
            "央视新闻", "央视网", "中国新闻网", "中国军视网", "pla daily", "china military", "china military online", "xinhua", "people's daily",
            "global times", "china daily", "cgtn", "ministry of national defense", "首页", "home"}
_MENU = ("PDF版下载", "上一版", "下一版", "上一期", "下一期", "往期回顾", "客户端", "浏览器版本", "升级至IE", "webkit", "返回首页", "设为首页", "加入收藏",
         "网站地图", "版权所有", "联系我们", "enable JavaScript", "browser version", "previous edition", "next edition", "accept cookies",
         "Privacy Policy", "Terms of Use", "all rights reserved")


def junk(title, body):
    """A page with menu text instead of an article. Long texts are never junk."""
    if len(body) >= 600:
        return False
    low = body.lower()
    return sum(m.lower() in low for m in _MENU) >= 3 or len(body) < 200 and title.strip().lower() in _OUTLETS
