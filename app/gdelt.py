"""GDELT's free news index: a file every 15 minutes, listing the articles it saw around the world.

It gives headlines and links, not article text. It needs no account. A day is about 1.2 GB to download."""
import datetime as dt
import html
import logging
import re
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor

import httpx

from . import config, extract
from .fetch import FetchError, clean_url, dedupe_key
from .match import clean_title

log = logging.getLogger("gdelt")
BASE = "https://storage.googleapis.com/data.gdeltproject.org/gdeltv2/"
STEP, STAMP = dt.timedelta(minutes=15), "%Y%m%d%H%M%S"
MAX_HOURS = 72  # after a long stop, older files are skipped
# Chinese military channels: every link is worth opening, whatever its headline says
MILITARY = re.compile(r"(^|\.)(81\.cn|chinamil\.com\.cn|mod\.gov\.cn)$|^(mil|military)\.(gmw\.cn|people\.com\.cn|cnr\.cn|china\.com|"
                      r"news\.sina\.com\.cn|ifeng\.com|huanqiu\.com)$")
_TITLE = re.compile(r"<PAGE_TITLE>(.*?)</PAGE_TITLE>")
_PUBLISHED = re.compile(r"<PAGE_PRECISEPUBTIMESTAMP>(\d{8})")  # present when the page states its time


def _day(m):
    try:
        return dt.datetime.strptime(m.group(1), "%Y%m%d").date() if m else None
    except ValueError:
        return None


def stamps(cursor, now=None):
    """File times not read yet, oldest first. The newest files are left for next time, as they can be late."""
    now = now or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    last = now - dt.timedelta(minutes=20)
    last = last.replace(minute=last.minute // 15 * 15, second=0, microsecond=0)
    start = dt.datetime.strptime(cursor, STAMP) + STEP if cursor else last - dt.timedelta(hours=config.GDELT_HOURS) + STEP
    start = max(start, last - dt.timedelta(hours=MAX_HOURS))
    return [(start + STEP * i).strftime(STAMP) for i in range(int((last - start) / STEP) + 1)] if start <= last else []


def rows(file, stamp, translated):
    """Yield (address, host, headline, language, date or None) from one zipped file."""
    with zipfile.ZipFile(file) as z, z.open(z.namelist()[0]) as f:
        for raw in f:
            c = raw.decode("utf-8", "replace").split("\t")
            if len(c) < 27 or not c[4].startswith(("http://", "https://")):
                continue
            if translated and "srclc:zho" not in c[25]:
                continue
            t = _TITLE.search(c[26])
            try:
                url = clean_url(c[4])
            except (FetchError, ValueError):
                continue
            yield url, re.sub(r"^https?://|[:/].*", "", url), html.unescape(t.group(1)).strip() if t else "", \
                "zh" if translated else "en", extract.date_in_url(url) or _day(_PUBLISHED.search(c[26]))


def links(matcher, cursor):
    """Read the new files. Returns the links worth opening, best first, and the new cursor."""
    todo = stamps(cursor)
    names = [(s, tr) for s in todo for tr in (False, True)]
    found, missing = {}, 0

    with httpx.Client(timeout=60, headers={"User-Agent": config.USER_AGENT}) as client:
        def read(job):
            stamp, translated = job
            name = f"{stamp}{'.translation' if translated else ''}.gkg.csv.zip"
            for attempt in (1, 2, 3):
                try:
                    out = []
                    with tempfile.TemporaryFile() as tmp:  # kept off the heap: a day is over a gigabyte
                        with client.stream("GET", BASE + name) as r:
                            if r.status_code == 404:  # GDELT now and then skips a file
                                return None
                            r.raise_for_status()
                            for chunk in r.iter_bytes():
                                tmp.write(chunk)
                        for url, host, title, lang, date in rows(tmp, stamp, translated):
                            title = clean_title(title)
                            matched = bool(title) and matcher.match(title, "", lang)[1]
                            if matched or MILITARY.search(host):
                                out.append({"url": url, "key": dedupe_key(url), "host": host, "title": title, "date": date, "matched": matched,
                                            "seen": dt.datetime.strptime(stamp, STAMP).date()})
                    return out
                except (httpx.HTTPError, zipfile.BadZipFile) as e:
                    log.info("%s: %s", name, e)
            return None

        with ThreadPoolExecutor(3) as ex:  # few at a time, to stay within a small server's memory
            for out in ex.map(read, names):
                missing += out is None
                for i in out or []:
                    found.setdefault(i["key"], i)
    if names and missing > len(names) / 2:
        raise FetchError(f"GDELT's files could not be read ({missing} of {len(names)} failed)")
    return sorted(found.values(), key=lambda i: not i["matched"]), todo[-1] if todo else cursor


def check():
    """Used by 'Check again' on the Sources page."""
    name = stamps(None)[-1] + ".gkg.csv.zip"
    try:
        httpx.head(BASE + name, timeout=30).raise_for_status()
    except httpx.HTTPError as e:
        return {"check_status": "blocked", "check_report": {"summary": f"GDELT's files could not be reached: {type(e).__name__}"}}
    return {"check_status": "ready", "check_report": {"summary": "GDELT's files can be read. They supply headlines and links; each "
            "chosen page is then opened for its text. When a page cannot be opened, the headline and link are kept."}}
