"""The dashboard."""
import csv
import datetime as dt
import hashlib
import hmac
import io
import json
import pathlib
import re
from collections import Counter
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit

import psycopg
from fastapi.exception_handlers import http_exception_handler
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import auth, categories, config, db, export as exporter, groq, rsshub, summary, telegram, translate, weekly
from .fetch import FetchError, clean_url

HERE = pathlib.Path(__file__).parent
auth.check()


@asynccontextmanager
async def lifespan(_):
    db.pool.open(wait=True, timeout=60)
    db.init()
    yield
    db.pool.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, https_only=config.COOKIE_SECURE,
                   same_site="lax", max_age=auth.HOURS * 3600)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
T = Jinja2Templates(directory=HERE / "templates")
T.env.globals.update(STRENGTHS=config.STRENGTHS, KINDS=config.KINDS, ai_on=bool(config.ANTHROPIC_API_KEY),
                     mt_on=translate.available(), mt_limit=config.MAX_TRANSLATE_CHARS, pdf_on=exporter.available(),
                     css_version=hashlib.sha256(b"".join((HERE / "static" / f).read_bytes() for f in ("style.css", "theme.css", "dark.css"))).hexdigest()[:10])  # browsers fetch a changed file at once
T.env.filters["local"] = lambda t: t.astimezone(config.TIMEZONE).strftime("%d %b %Y, %H:%M") if t else "never"
T.env.filters["day"] = lambda d: f"{d.day} {d:%B %Y}" if d else "undated"
T.env.filters["host"] = lambda u: urlsplit(u).hostname or u


@app.middleware("http")
async def headers(request, call_next):
    r = await call_next(request)
    r.headers["Content-Security-Policy"] = ("default-src 'none'; style-src 'self'; img-src 'self'; font-src 'self'; form-action 'self'; "
                                            "base-uri 'none'; frame-ancestors 'none'")
    r.headers["Referrer-Policy"] = "no-referrer"
    r.headers["X-Content-Type-Options"] = "nosniff"
    if not request.url.path.startswith("/static/"):
        r.headers["Cache-Control"] = "no-store"  # nothing stays in the browser after signing out
    return r


class LoginNeeded(Exception):
    pass


@app.exception_handler(StarletteHTTPException)
async def http_error(request, e):
    if request.url.path == "/keywords-many" and "exceeded maximum size" in str(e.detail):
        return back(request, "/keywords", "That is too much text for one go, so nothing was added. Paste it in smaller parts.")
    return await http_exception_handler(request, e)


@app.exception_handler(LoginNeeded)
async def to_login(request, _):
    return RedirectResponse("/login", 303)


def user(request: Request):
    session = auth.find(request.session.get("s"))
    if not session:
        raise LoginNeeded
    request.state.csrf = session["csrf"]
    db.load_categories()  # another page or process may have changed them
    return request


def posted(request: Request, csrf: str = Form("")):
    user(request)
    if not hmac.compare_digest(csrf.encode(), request.state.csrf.encode()):
        raise HTTPException(403, "This form has expired. Go back, reload the page and try again.")
    return request


def page(request, name, **ctx):
    ctx["CATEGORIES"], ctx["KW_CATEGORIES"] = config.CATEGORIES, config.KEYWORD_CATEGORIES
    ctx["csrf"] = getattr(request.state, "csrf", "")
    ctx["flash"] = request.session.pop("flash", None)
    return T.TemplateResponse(request, name, ctx)


def back(request, to, message=None):
    if message:
        request.session["flash"] = message
    return RedirectResponse(to, 303)


# ---- login ----
async def login_form(request: Request):
    """The sign-in form, read with a size limit because anyone can send it."""
    body = b""
    async for part in request.stream():
        body += part
        if len(body) > 16_384:
            raise HTTPException(413, "That is too long.")
    return dict(parse_qsl(body.decode("utf-8", "replace")))


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return page(request, "login.html", error=None)


@app.post("/login")
def login(request: Request, form: dict = Depends(login_form)):
    key = auth.who(request)
    if not auth.attempt(key):
        return T.TemplateResponse(request, "login.html", {"error": f"Too many attempts. Try again in {auth.MINUTES} minutes."}, 429)
    if not auth.right(form.get("username", ""), form.get("password", "")):
        return T.TemplateResponse(request, "login.html", {"error": "That username or password is not right."}, 401)
    auth.forgive(key)
    auth.end(request.session.get("s"))
    request.session.clear()
    request.session["s"] = auth.start()
    r = RedirectResponse("/", 303)
    r.set_cookie(auth.DEVICE, auth.device_cookie(request), max_age=auth.DEVICE_AGE, path="/login",
                 secure=config.COOKIE_SECURE, httponly=True, samesite="lax")
    return r


@app.post("/logout")
def logout(request: Request = Depends(posted)):
    auth.end(request.session.get("s"))
    request.session.clear()
    return RedirectResponse("/login", 303)


@app.post("/look")
def choose_look(look: str = Form(""), back_to: str = Form("/", alias="back"), request: Request = Depends(posted)):
    """Light, dark, or as the device is set. Kept in this browser only."""
    if not re.fullmatch(r"/(?![/\\])[\x21-\x7e]*", back_to):  # only a page of this site
        back_to = "/"
    r = RedirectResponse(back_to, 303)
    if look in ("light", "dark"):
        r.set_cookie("look", look, max_age=365 * 86400, secure=config.COOKIE_SECURE, httponly=True, samesite="lax")
    else:
        r.delete_cookie("look", secure=config.COOKIE_SECURE, httponly=True, samesite="lax")
    return r


@app.get("/health", response_class=PlainTextResponse)
def health():
    db.q("SELECT 1")
    return "ok"


# ---- daily report ----
# Within a story, the page with text from the most official source comes first
LEAD_ORDER = "array_position(ARRAY['prc_government','state_media','foreign_government','press','think_tank','index'], y.kind)"
VIEWS = {"relevant": "Report", "needs_review": "Needs review", "rejected": "Filtered out"}


def filters(kind, source, text, view):
    """The part of the query that does not depend on the day or category."""
    where, p = ["s.status = %(view)s"], {"view": view, "tz": str(config.TIMEZONE)}
    if kind in config.KINDS:
        where.append("EXISTS (SELECT 1 FROM articles x JOIN sources y ON y.id = x.source_id WHERE x.story_id = s.id AND y.kind = %(kind)s)")
        p["kind"] = kind
    if source.isdigit():
        where.append("EXISTS (SELECT 1 FROM articles x WHERE x.story_id = s.id AND x.source_id = %(source)s)")
        p["source"] = int(source)
    if text.strip():
        where.append("""(s.title_en ILIKE %(text)s OR s.summary_en ILIKE %(text)s OR EXISTS (
                         SELECT 1 FROM articles x WHERE x.story_id = s.id AND (x.title ILIKE %(text)s OR x.body ILIKE %(text)s
                             OR x.title_en ILIKE %(text)s OR x.body_en ILIKE %(text)s)))""")
        p["text"] = "%" + text.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return where, p


def overview(kind, source, text, view, last_day):
    """Stories per category for each of the 14 days up to the newest one."""
    if not last_day:
        return {"days": [], "rows": []}
    where, p = filters(kind, source, text, view)
    p.update(start=last_day - dt.timedelta(days=13), end=last_day)
    found = {(r["category"], r["d"]): r["n"] for r in db.q(f"""
        SELECT * FROM (SELECT s.category, (s.first_seen AT TIME ZONE %(tz)s)::date AS d, count(*) AS n
                       FROM stories s WHERE {" AND ".join(where)} GROUP BY 1, 2) x WHERE d BETWEEN %(start)s AND %(end)s""", p)}
    if not found:
        return {"days": [], "rows": []}
    first, most = min(d for _, d in found), max(found.values())
    days = [first + dt.timedelta(days=i) for i in range((last_day - first).days + 1)]

    def cell(k, d):
        n = found.get((k, d), 0)
        return {"day": d, "n": n, "depth": min(4, 1 + 4 * (n - 1) // most) if n else 0}
    return {"days": days, "rows": [{"key": k, "cells": [cell(k, d) for d in days]} for k in config.CATEGORIES]}


def selection(day, category, kind, source, text, view):
    """The stories that match the filters, in sections. The page and the exports both use this."""
    view = view if view in VIEWS else "relevant"
    days = [r["d"] for r in db.q("""SELECT DISTINCT (first_seen AT TIME ZONE %s)::date AS d FROM stories
                                    WHERE status = %s ORDER BY d DESC LIMIT 60""", (str(config.TIMEZONE), view))]
    try:
        chosen = dt.date.fromisoformat(day) if day and day != "all" else None
    except ValueError:
        chosen = None
    if not chosen and day != "all" and not text:
        chosen = days[0] if days else None
    where, p = filters(kind, source, text, view)
    if chosen:
        where.append("(s.first_seen AT TIME ZONE %(tz)s)::date = %(day)s")
        p["day"] = chosen
    sql = " AND ".join(where)
    counts = {r["category"]: r["n"] for r in db.q(f"SELECT category, count(*) AS n FROM stories s WHERE {sql} GROUP BY 1", p)}
    if category in config.CATEGORIES:
        sql += " AND (s.category = %(cat)s OR %(cat)s = ANY(s.tags))"
        p["cat"] = category
    stories = db.q(f"""SELECT s.*, a.items FROM stories s JOIN LATERAL (
            SELECT json_agg(json_build_object('title', x.title, 'title_en', x.title_en, 'excerpt_en', left(x.body_en, 420), 'url', x.url, 'link', x.link, 'lang', x.lang, 'source', coalesce(x.outlet, y.name),
                     'kind', y.kind, 'excerpt', left(x.body, 260))
                     ORDER BY x.body = '', {LEAD_ORDER}, x.id) AS items
            FROM articles x JOIN sources y ON y.id = x.source_id WHERE x.story_id = s.id) a ON true
        WHERE {sql} ORDER BY s.published_on DESC NULLS LAST, s.id DESC LIMIT 400""", p)
    groups = [(k, [s for s in stories if s["category"] == k]) for k in config.CATEGORIES]
    known = {s["id"] for _, g in groups for s in g}
    if category in config.CATEGORIES:
        groups = [(category, stories)]
    rest = [s for s in stories if s["id"] not in known]
    if rest and category not in config.CATEGORIES:
        groups.append((None, rest))
    return {"view": view, "days": days, "chosen": chosen, "stories": stories, "counts": counts, "groups": [g for g in groups if g[1]]}


@app.get("/", response_class=HTMLResponse)
def report(request: Request = Depends(user), day: str = "", category: str = "", kind: str = "", source: str = "",
           text: str = "", view: str = "relevant"):
    x = selection(day, category, kind, source, text, view)
    view, days, chosen, stories, counts = x["view"], x["days"], x["chosen"], x["stories"], x["counts"]
    f = {"day": day, "category": category, "kind": kind, "source": source, "text": text, "view": view}

    def link(**change):
        return "/?" + urlencode({k: v for k, v in {**f, **change}.items() if v})

    def export_link(kind_of_file, section=""):
        # The day is always named, so that a file made after midnight still matches the page
        return f"/export.{kind_of_file}?" + urlencode({k: v for k, v in {**f, "day": str(chosen or "all"), "section": section}.items() if v})

    names = db.q("SELECT id, name FROM sources ORDER BY name")
    applied = [config.CATEGORIES.get(category), chosen and day and exporter.day(chosen), config.KINDS.get(kind),
               next((s["name"] for s in names if str(s["id"]) == source), None), text.strip() and f'"{text.strip()}"']
    applied = [x for x in applied if x]
    waiting = db.one("SELECT count(*) AS n FROM stories WHERE status IN ('pending', 'submitted')")["n"]
    review = db.one("SELECT count(*) AS n FROM stories WHERE status = 'needs_review'")["n"]
    last = db.one("SELECT * FROM runs WHERE state IN ('done', 'failed') ORDER BY id DESC LIMIT 1")
    # Only for one whole day: a summary next to filtered stories would not match them
    daily = summary.for_page(chosen) if chosen and view == "relevant" and not (category or kind or source or text.strip()) else None
    return page(request, "report.html", groups=x["groups"], export_link=export_link, total=len(stories) if category in config.CATEGORIES else sum(counts.values()),
                shown=len(stories), days=days, chosen=chosen, f=f, link=link, views=VIEWS, waiting=waiting,
                review=review, last=last, sources=names, applied=applied,
                overview=overview(kind, source, text, view, days[0] if days else None), daily=daily, tab="report")


def download(content, name, media_type):
    return Response(content, media_type=media_type, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                             "Cache-Control": "no-store"})


@app.get("/export.{ext}")
def export_report(ext: str, request: Request = Depends(user), day: str = "", category: str = "", kind: str = "", source: str = "",
                  text: str = "", view: str = "relevant", section: str = ""):
    if ext not in ("pdf", "xlsx"):
        raise HTTPException(404)
    x = selection(day, category, kind, source, text, view)
    groups = [(k, g) for k, g in x["groups"] if not section or (k or "none") == section]
    name = "-".join(["chinalens", section if section in config.CATEGORIES else "stories", str(x["chosen"] or "all-days")]) + "." + ext
    if ext == "xlsx":
        return download(exporter.report_xlsx([s for _, g in groups for s in g]), name,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    if not exporter.available():
        raise HTTPException(503, "The PDF font is missing. Run models/get.py, or build the Docker image again.")
    title = config.CATEGORIES.get(section, "No category") if section else VIEWS[x["view"]]
    subtitle = exporter.day(x["chosen"]) if x["chosen"] else "All days"
    if text.strip():
        subtitle += f', search: "{text.strip()[:80]}"'
    if kind in config.KINDS:
        subtitle += f", {config.KINDS[kind]}"
    if source.isdigit() and (s := db.one("SELECT name FROM sources WHERE id = %s", (int(source),))):
        subtitle += f", {s['name']}"
    return download(exporter.report_pdf(title, subtitle, [(config.CATEGORIES.get(k, "No category"), g) for k, g in groups],
                                      len(x["stories"]) >= 400), name, "application/pdf")


@app.get("/summary/{day}.pdf")
def summary_file(day: str, request: Request = Depends(user)):
    if not exporter.available():
        raise HTTPException(503, "The PDF font is missing. Run models/get.py, or build the Docker image again.")
    try:
        found = summary.pdf_of(dt.date.fromisoformat(day))
    except ValueError:
        found = None
    if not found:
        raise HTTPException(404)
    return download(found, f"chinalens-summary-{dt.date.fromisoformat(day)}.pdf", "application/pdf")


def load_story(sid):
    s = db.one("SELECT * FROM stories WHERE id = %s", (sid,))
    if not s:
        raise HTTPException(404)
    arts = db.q(f"""SELECT a.*, coalesce(a.outlet, y.name) AS source, y.kind FROM articles a JOIN sources y ON y.id = a.source_id
                   WHERE a.story_id = %s ORDER BY a.body = '', {LEAD_ORDER}, a.id""", (sid,))
    return s, arts


@app.get("/story/{sid}/export.pdf")
def export_story(sid: int, request: Request = Depends(user)):
    s, arts = load_story(sid)
    if not exporter.available():
        raise HTTPException(503, "The PDF font is missing. Run models/get.py, or build the Docker image again.")
    return download(exporter.story_pdf(s, arts), f"chinalens-story-{sid}.pdf", "application/pdf")


@app.get("/story/{sid}", response_class=HTMLResponse)
def story(sid: int, request: Request = Depends(user)):
    s, arts = load_story(sid)
    kws = db.q("SELECT en, zh FROM keywords WHERE id = ANY(%s) ORDER BY en", ([i for a in arts for i in a["keyword_ids"]],))
    # The translation keeps the paragraphs of the original, so the two can stand side by side
    lines = lambda text: [p for p in (text or "").split("\n") if p.strip()]
    en, zh = lines(arts[0]["body_en"]), lines(arts[0]["body"])
    return page(request, "story.html", s=s, arts=arts, kws=kws, pairs=list(zip(en, zh)) if len(en) == len(zh) else None, tab="report")


@app.post("/story/{sid}")
def correct(sid: int, status: str = Form(...), category: str = Form(""), request: Request = Depends(posted)):
    if status not in ("relevant", "rejected"):
        raise HTTPException(400)
    db.q("UPDATE stories SET status = %s, category = COALESCE(%s, category) WHERE id = %s",
         (status, category if category in config.CATEGORIES else None, sid))
    return back(request, f"/story/{sid}", "Saved.")


# ---- sources ----
@app.get("/sources", response_class=HTMLResponse)
def sources(request: Request = Depends(user)):
    rows = db.q("""SELECT s.*, a.articles,
                          coalesce(a.newest, s.created_at) < now() - interval '3 days' AS quiet, a.newest
                   FROM sources s LEFT JOIN LATERAL (SELECT count(*) AS articles, max(fetched_at) AS newest
                                                     FROM articles WHERE source_id = s.id) a ON true
                   ORDER BY active DESC, (check_status = 'ready') DESC, name""")
    busy = any(r["check_status"] in ("unchecked", "checking") for r in rows)
    groups = {"Being checked": [], "Needs attention": [], "Collecting": [], "Paused or not allowed": []}
    for r in rows:
        if r["check_status"] in ("unchecked", "checking"):
            groups["Being checked"].append(r)
        elif r["check_status"] == "not_allowed" or r["paused"] or (r["check_status"] == "ready" and not r["active"]):
            groups["Paused or not allowed"].append(r)
        elif r["active"] and r["check_status"] != "failing" and not r["fail_count"]:
            groups["Collecting"].append(r)
        else:
            groups["Needs attention"].append(r)
    return page(request, "sources.html", rows=rows, groups=groups, busy=busy, tab="sources")


@app.post("/sources")
def add_source(url: str = Form(...), name: str = Form(""), kind: str = Form("press"), lang: str = Form("en"),
               request: Request = Depends(posted)):
    url = url.strip()
    try:
        url = rsshub.address(url) or clean_url(url if "://" in url else "https://" + url)
    except (FetchError, ValueError):
        return back(request, "/sources", "That is not a web address that can be checked.")
    if kind not in config.KINDS or lang not in ("en", "zh"):
        raise HTTPException(400)
    r = db.one("INSERT INTO sources (name, url, kind, lang) VALUES (%s,%s,%s,%s) ON CONFLICT (url) DO NOTHING RETURNING id",
               (name.strip()[:120] or urlsplit(url).hostname or url, url, kind, lang))
    if not r:
        r = db.one("SELECT id FROM sources WHERE url = %s", (url,))
        return back(request, f"/sources/{r['id']}", "This website is already in the list.")
    return back(request, f"/sources/{r['id']}", "Added. The check is running now, and collecting starts by itself if it passes.")


@app.get("/sources/{sid}", response_class=HTMLResponse)
def source(sid: int, request: Request = Depends(user)):
    s = db.one("SELECT * FROM sources WHERE id = %s", (sid,))
    if not s:
        raise HTTPException(404)
    return page(request, "source.html", s=s, busy=s["check_status"] in ("unchecked", "checking"), tab="sources")


@app.post("/sources/{sid}")
def change_source(sid: int, action: str = Form(...), request: Request = Depends(posted)):
    s = db.one("SELECT * FROM sources WHERE id = %s", (sid,))
    if not s:
        raise HTTPException(404)
    if action == "check":
        db.q("UPDATE sources SET check_status = 'unchecked' WHERE id = %s AND check_status <> 'checking'", (sid,))
        message = "The check is running now."
    elif action == "start" and s["check_status"] == "ready":
        db.q("UPDATE sources SET active = true, paused = false, fail_count = 0, last_error = NULL WHERE id = %s", (sid,))
        message = "Collecting from the next run."
    elif action == "pause":
        db.q("UPDATE sources SET active = false, paused = true WHERE id = %s", (sid,))
        message = "Paused. Articles already saved are kept."
    elif action == "headlines":
        db.q("UPDATE sources SET headline_only = NOT headline_only WHERE id = %s", (sid,))
        message = "Saved."
    else:
        raise HTTPException(400)
    return back(request, f"/sources/{sid}", message)


# ---- keywords ----
PER_PAGE = 50
STATES = {"on": "In use", "off": "Turned off", "all": "All"}


def keyword_state(category="", text="", state="on", weight="", page=""):
    """The filters and page, with anything unknown dropped."""
    page = str(page)
    return {"category": category if category in config.KEYWORD_CATEGORIES else "",
            "text": " ".join(text.replace("\0", " ").split())[:120],
            "state": state if state in STATES else "on",
            "weight": weight if weight in map(str, config.STRENGTHS) else "",
            "page": max(1, int(page)) if page.isascii() and page.isdecimal() and len(page) < 7 else 1}


def keyword_query(k, **change):
    """The state as a query string. A changed filter starts again at page 1."""
    k = {**k, **({} if set(change) <= {"page", "edit", "tick", "add"} else {"page": 1}), **change}
    return urlencode({n: v for n, v in k.items() if v and (n, v) not in (("state", "on"), ("page", 1))})


def keyword_back(request, back_to, message, kid=None, show=False):
    """Return to the page and filters the form was sent from. The address is rebuilt from known parts only."""
    given = dict(parse_qsl(back_to[:2000]))
    k = keyword_state(**{n: given[n] for n in ("category", "text", "state", "weight", "page") if n in given})
    if kid:  # an edited keyword may have moved to another page
        place = next((i for i, r in enumerate(find_keywords(k)) if r["id"] == kid), None)
        if place is None and show:  # the filters hide it, so leave them
            k = keyword_state(state="all")
            place = next((i for i, r in enumerate(find_keywords(k)) if r["id"] == kid), None)
        if place is None:
            kid = None
        else:
            k["page"] = place // PER_PAGE + 1
    query = keyword_query(k)
    return back(request, "/keywords" + ("?" + query if query else "") + (f"#k{kid}" if kid else "#list"), message)


def letter_of(term):
    c = term[:1].upper()
    return c if "A" <= c <= "Z" else "0-9"


HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
HIDDEN = re.compile(r"[\x00-\x08\x0e-\x1f\u200b-\u200f\u2060\ufeff]")  # characters nobody can see, often copied along


def clean_term(text):
    return " ".join(HIDDEN.sub("", text).split())


def find_keywords(k, any_category=False):
    like = "%" + k["text"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = db.q("""SELECT * FROM keywords WHERE (en ILIKE %(like)s OR zh ILIKE %(like)s)
                     AND (%(state)s = 'all' OR enabled = (%(state)s = 'on'))
                     AND (%(weight)s = '' OR weight::text = %(weight)s)
                     AND (%(category)s = '' OR category = %(category)s)""",
                {**k, "like": like, "category": "" if any_category else k["category"]})
    return sorted(rows, key=lambda r: (letter_of(r["en"]) != "0-9", r["en"].lower()))


def page_numbers(page, pages):
    """The first, last and nearby pages. None marks a gap."""
    near = sorted({1, pages, *range(max(1, page - 2), min(pages, page + 2) + 1)})
    out = []
    for p in near:
        if out and p - out[-1] == 2:
            out.append(p - 1)
        elif out and p - out[-1] > 2:
            out.append(None)
        out.append(p)
    return out


@app.get("/keywords", response_class=HTMLResponse)
def keywords(request: Request = Depends(user), category: str = "", text: str = "", state: str = "on", weight: str = "",
             page_no: str = Query("1", alias="page"), edit: str = "", tick: str = "", add: str = ""):
    k = keyword_state(category, text, state, weight, page_no)
    found = find_keywords(k, any_category=True)
    counts = Counter(r["category"] for r in found)
    rows = [r for r in found if not k["category"] or r["category"] == k["category"]]
    pages = max(1, -(-len(rows) // PER_PAGE))
    k["page"] = min(k["page"], pages)
    letters = {}
    for i, r in enumerate(rows):
        letters.setdefault(letter_of(r["en"]), (i // PER_PAGE + 1, r["id"]))
    start = (k["page"] - 1) * PER_PAGE
    editing = db.one("SELECT * FROM keywords WHERE id::text = %s", (edit.replace("\0", ""),)) if edit else None
    n = db.one("SELECT count(*) AS total, count(*) FILTER (WHERE enabled) AS on FROM keywords")
    elsewhere = 0 if rows or k["state"] == "all" else len(find_keywords({**k, "state": "all"}))
    return page(request, "keywords.html", elsewhere=elsewhere, rows=rows[start:start + PER_PAGE], start=start, found=len(rows), n=n, k=k, counts=counts,
                everything=len(found), pages=pages, numbers=page_numbers(k["page"], pages), letters=letters, states=STATES,
                link=lambda **change: "/keywords?" + keyword_query(k, **change) + ("" if "edit" in change else "#add" if "add" in change else "#list"), here=keyword_query(k), tick=bool(tick), adding=bool(add),
                editing=editing, tab="keywords")


@app.post("/keywords")
def save_keyword(id: int = Form(0), en: str = Form(""), zh: str = Form(""), category: str = Form(...),
                 weight: int = Form(2), ignore: str = Form(""), back_to: str = Form("", alias="back"), request: Request = Depends(posted)):
    en, zh, ignore = clean_term(en)[:120], clean_term(zh)[:60], clean_term(ignore)[:500]
    if HAN.search(en):
        return keyword_back(request, back_to, "Nothing was saved: the English box holds Chinese text. Put it in the Chinese box.")
    if not en or category not in config.KEYWORD_CATEGORIES or weight not in config.STRENGTHS:
        return keyword_back(request, back_to, "An English term and a category are needed.")
    try:
        if id:
            if not db.q("UPDATE keywords SET en=%s, zh=%s, category=%s, weight=%s, ignore=%s WHERE id=%s RETURNING id", (en, zh, category, weight, ignore, id)):
                return keyword_back(request, back_to, "Nothing was saved: that keyword has been deleted.")
        else:
            db.q("INSERT INTO keywords (en, zh, category, weight, ignore) VALUES (%s,%s,%s,%s,%s)", (en, zh, category, weight, ignore))
    except psycopg.errors.UniqueViolation:
        r = db.one("SELECT id, enabled FROM keywords WHERE lower(en) = lower(%s)", (en,))
        return keyword_back(request, back_to, f'"{en}" is already in the list' + (", but turned off." if r and not r["enabled"] else "."),
                            r and r["id"], show=True)
    return keyword_back(request, back_to, f'{"Saved" if id else "Added"} "{en}". It applies from the next run.', id)


def read_keyword_lines(text):
    """Pairs from pasted lines such as 'coast guard, 海警', and the lines that could not be read."""
    quotes, stops = "\"“”„«»", "。．.；;，,"
    pairs, bad = [], []
    for line in HIDDEN.sub("", text).splitlines():
        # Leave out the bullet or number of a copied list
        line = re.sub(r"^(?:[-*•·●▪–—]\s+|[•·●▪]|\(?\d{1,4}[.)、]\s*(?=[^\d\s]))", "", line.strip())
        if not line:
            continue
        if line.startswith('"') and line.count('"') % 2 == 0:  # copied from a CSV file
            parts = next(csv.reader([line], skipinitialspace=True))
        else:
            parts = re.split(r"[,，;；\t]", line)
        parts = [" ".join(p.split()).strip(quotes).strip() for p in parts]
        while len(parts) > 1 and not parts[-1]:
            parts.pop()  # a separator at the end of the line
        en, zh = (parts + [""])[:2]
        if HAN.search(en) and zh and not HAN.search(zh):
            en, zh = zh, en
        zh = zh.rstrip(stops)
        if en.count(".") == 1:  # a full stop, not an abbreviation such as U.S.
            en = en.rstrip(".")
        if len(parts) > 2 or not en or HAN.search(en) or (zh and not HAN.search(zh)) or re.search(r"[/／、|]", zh) \
                or not re.search(r"\w", en) or len(en) > 120 or len(zh) > 60:
            if [p.lower() for p in parts] != ["english", "chinese"]:  # a heading is not a mistake
                bad.append(line)
        else:
            pairs.append((en, zh))
    return pairs, bad


@app.post("/keywords-many")
def add_many(lines: str = Form(""), category: str = Form(...), weight: int = Form(2), back_to: str = Form("", alias="back"),
             request: Request = Depends(posted)):
    if category not in config.KEYWORD_CATEGORIES or weight not in config.STRENGTHS:
        raise HTTPException(400)
    pairs, bad = read_keyword_lines(lines)
    if not pairs and not bad:
        return keyword_back(request, back_to, "Paste at least one keyword first.")
    added = len(db.q("""INSERT INTO keywords (en, zh, category, weight, ignore)
                        SELECT en, zh, %s, %s, '' FROM unnest(%s::text[], %s::text[]) AS t(en, zh)
                        ON CONFLICT (lower(en)) DO NOTHING RETURNING id""",
                     (category, weight, [p[0] for p in pairs], [p[1] for p in pairs]))) if pairs else 0
    message = f"{added} added, {len(pairs) - added} already there, {len(bad)} not readable."
    off = db.one("SELECT count(*) AS n FROM keywords WHERE NOT enabled AND lower(en) = ANY(%s)", ([p[0].lower() for p in pairs],))["n"]
    if off:
        message += f" {off} of those already there {'is' if off == 1 else 'are'} turned off."
    if bad:  # kept short, because the message travels in a cookie
        message += " Not readable: " + "; ".join(f'"{b[:40]}"' for b in bad[:3]) + (" and others." if len(bad) > 3 else ".")
    return keyword_back(request, back_to, message + (" New keywords apply from the next run." if added else ""))


@app.post("/keywords-change")
def change_keywords(ids: list[int] = Form([]), todo: str = Form(""), toggle: int = Form(0), confirmed: str = Form(""),
                    back_to: str = Form("", alias="back"), request: Request = Depends(posted)):
    if toggle:
        r = db.one("UPDATE keywords SET enabled = NOT enabled WHERE id = %s RETURNING en, enabled", (toggle,))
        return keyword_back(request, back_to, f'"{r["en"]}" is turned {"on" if r["enabled"] else "off"}. It applies from the next run.'
                            if r else "That keyword no longer exists.", r and toggle)
    if not ids:
        return keyword_back(request, back_to, "Tick at least one keyword first.")
    what, _, value = todo.partition(":")
    if what in ("on", "off") and not value:
        rows = db.q("UPDATE keywords SET enabled = %s WHERE id = ANY(%s) RETURNING id", (what == "on", ids))
        done = f"turned {what}"
    elif what == "weight" and value in map(str, config.STRENGTHS):
        rows = db.q("UPDATE keywords SET weight = %s WHERE id = ANY(%s) RETURNING id", (int(value), ids))
        done = f"set to {config.STRENGTHS[int(value)].lower()}"
    elif what == "category" and value in config.KEYWORD_CATEGORIES:
        rows = db.q("UPDATE keywords SET category = %s WHERE id = ANY(%s) RETURNING id", (value, ids))
        done = f"moved to {config.KEYWORD_CATEGORIES.get(value, value)}"
    elif todo == "delete" and confirmed == "yes":
        rows = db.q("DELETE FROM keywords WHERE id = ANY(%s) RETURNING id", (ids,))
        done = "deleted"
    elif todo == "delete":
        rows = db.q("SELECT * FROM keywords WHERE id = ANY(%s) ORDER BY lower(en)", (ids,))
        if not rows:
            return keyword_back(request, back_to, "Those keywords no longer exist.")
        k = keyword_state(**{n: v for n, v in parse_qsl(back_to[:2000]) if n in ("category", "text", "state", "weight", "page")})
        return page(request, "keywords_delete.html", rows=rows, here=keyword_query(k), tab="keywords")
    else:
        return keyword_back(request, back_to, "Choose what to do with the ticked keywords.")
    return keyword_back(request, back_to, f"{len(rows)} {'keyword' if len(rows) == 1 else 'keywords'} {done}. It applies from the next run.")


FORMULA = tuple("=+-@'")


def from_cell(text):
    text = clean_term(text or "")
    return text[1:] if text.startswith("'") and text[1:2] in FORMULA else text


@app.get("/keywords.csv")
def export(request: Request = Depends(user)):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["english", "chinese", "category", "weight", "enabled", "ignore"])
    for k in db.q("SELECT * FROM keywords ORDER BY category, lower(en)"):
        # A leading ' stops spreadsheet programs from running a cell as a formula. The import takes it off again
        cell = [("'" + v if v[:1] in FORMULA else v) if v else "" for v in (k["en"], k["zh"], k["ignore"])]
        w.writerow([*cell[:2], k["category"], k["weight"], str(k["enabled"]).lower(), cell[2]])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="keywords.csv"'})


@app.post("/keywords-import")
def import_csv(file: UploadFile, back_to: str = Form("", alias="back"), request: Request = Depends(posted)):
    try:
        data = file.file.read(2_000_001)
        if len(data) > 2_000_000:
            return keyword_back(request, back_to, "Nothing was imported: the file is over 2 MB. Split it into smaller files.")
        rows = [{(h or "").strip().lower(): v for h, v in r.items() if h is not None}
                for r in csv.DictReader(io.StringIO(data.decode("utf-8-sig").replace("\0", "")))]
    except (UnicodeDecodeError, csv.Error):
        return keyword_back(request, back_to, "The file could not be read. Save it as CSV (UTF-8) and try again.")
    if rows and not {"english", "category"} <= rows[0].keys():
        return keyword_back(request, back_to, "Nothing was imported: the first line must name the columns, with at least english and category.")
    done = bad = 0
    # The export holds keys, so an exact key comes before a name that happens to be spelled the same
    known = config.KEYWORD_CATEGORIES
    names = {**{c: c for c in known}, **{categories.same(name): c for c, name in known.items()}}
    for r in rows:
        en, cat, weight = from_cell(r["english"])[:120], clean_term(r["category"] or ""), (r.get("weight") or "2").strip()
        cat, ignore = cat if cat in known else names.get(categories.same(cat)), None if r.get("ignore") is None else from_cell(r["ignore"])[:500]
        if not en or not cat or weight not in ("0", "1", "2"):
            bad += 1
            continue
        db.q("""INSERT INTO keywords (en, zh, category, weight, enabled, ignore) VALUES (%s,%s,%s,%s,%s,coalesce(%s, ''))
                ON CONFLICT (lower(en)) DO UPDATE SET zh = excluded.zh, category = excluded.category,
                weight = excluded.weight, enabled = excluded.enabled, ignore = coalesce(%s, keywords.ignore)""",
             (en, from_cell(r.get("chinese"))[:60], cat, int(weight),
              (r.get("enabled") or "true").strip().lower() != "false", ignore, ignore))
        done += 1
    return keyword_back(request, back_to, f"{done} keywords added or updated" + (f", {bad} rows skipped, because the English term is missing or the category or weight is not one of those in the export." if bad else "."))


# ---- categories ----
def amount(n, one, many):
    return f"{n} {one if n == 1 else many}"


@app.get("/categories", response_class=HTMLResponse)
def list_categories(request: Request = Depends(user), edit: str = "", added: str = ""):
    return page(request, "categories.html", held=categories.held(), edit=edit, added=added, tab="keywords")


@app.post("/categories")
def add_category(name: str = Form(""), request: Request = Depends(posted)):
    try:
        key = categories.add(clean_term(name))
    except categories.Refused as e:
        return back(request, "/categories", str(e))
    return back(request, f"/categories?added={key}", "Category added.")


@app.post("/categories/{key}")
def rename_category(key: str, name: str = Form(""), request: Request = Depends(posted)):
    try:
        categories.rename(key, clean_term(name))
    except categories.Refused as e:
        return back(request, "/categories", str(e))
    return back(request, "/categories", "Category renamed. Its keywords and stories stay in it.")


@app.get("/categories/{key}/remove", response_class=HTMLResponse)
def confirm_remove(key: str, request: Request = Depends(user)):
    known = config.CATEGORIES
    if key not in known or len(known) == 1:
        return back(request, "/categories", "The last category cannot be removed." if key in known else categories.GONE)
    return page(request, "categories_remove.html", key=key, title=known[key], held=categories.held().get(key),
                others={k: n for k, n in known.items() if k != key}, tab="keywords")


@app.post("/categories/{key}/remove")
def remove_category(key: str, to: str = Form(""), request: Request = Depends(posted)):
    try:
        name, other, keywords, stories = categories.remove(key, to)
    except categories.Refused as e:
        db.load_categories()
        return back(request, f"/categories/{key}/remove" if key in config.CATEGORIES and len(config.CATEGORIES) > 1 else "/categories", str(e))
    return back(request, "/categories", f'"{name}" is removed. {amount(keywords, "keyword", "keywords")} and '
                                        f'{amount(stories, "story", "stories")} moved to "{other}".')


# ---- runs ----
@app.get("/runs", response_class=HTMLResponse)
def runs(request: Request = Depends(user)):
    rows = db.q("SELECT * FROM runs ORDER BY id DESC LIMIT 30")
    age = db.setting("max_age", config.MAX_AGE_DAYS)
    # Not called busy: that reloads the page every few seconds, which would undo a choice not saved yet
    return page(request, "runs.html", rows=rows, running=any(r["state"] in ("queued", "running") for r in rows),
                run_at=config.RUN_AT, tz=str(config.TIMEZONE), groq_note=groq.note(), telegram=telegram.for_page(), tab="runs",
                age=age, ages={age: f"The past {age} days", **config.AGE_CHOICES},
                per_source=db.setting("max_per_source", config.MAX_NEW_PER_SOURCE), per_sources=config.PER_SOURCE_CHOICES)


@app.post("/runs/limits")
def run_limits(age: str = Form(""), per_source: str = Form(""), request: Request = Depends(posted)):
    if age not in config.AGE_CHOICES or per_source not in map(str, config.PER_SOURCE_CHOICES):
        raise HTTPException(400, "Choose one of the listed limits.")
    db.save_setting("max_age", age)
    db.save_setting("max_per_source", per_source)
    return back(request, "/runs", "Saved. The limits apply from the next run.")


@app.post("/runs/telegram")
def disconnect_chat(chat: int = Form(...), request: Request = Depends(posted)):
    name = telegram.disconnect(chat)
    return back(request, "/runs", f'"{name}" is disconnected. Nothing more is sent there.' if name is not None else "That chat was already disconnected.")


@app.post("/runs")
def run_now(request: Request = Depends(posted)):
    if db.one("SELECT 1 FROM runs WHERE state IN ('queued', 'running')"):
        return back(request, "/runs", "A run is already in progress.")
    db.q("INSERT INTO runs (trigger) VALUES ('manual')")
    return back(request, "/runs", "Started.")


# ---- weekly report ----
@app.get("/weekly", response_class=HTMLResponse)
def weekly_page(request: Request = Depends(user)):
    rows = weekly.listing()
    return page(request, "weekly.html", rows=rows, choices=weekly.choices(), period=exporter.period, ai=groq.enabled(), contact=groq.CONTACT,
                waiting=groq.note(), newest=next((r for r in rows if r["report"] and r["report"]["brief"]), None), tab="weekly")


@app.post("/weekly")
def make_weekly(week: str = Form(""), request: Request = Depends(posted)):
    if not groq.enabled():
        return back(request, "/weekly", "Nothing was started, because GROQ_API_KEY is empty.")
    offered = {str(s): (s, f) for s, f in weekly.choices()}
    start, finish = offered.get(week) or weekly.choices()[0]
    if not weekly.request(start, finish):
        return back(request, "/weekly", "That week's report is already being made.")
    return back(request, "/weekly", f"Started: {exporter.period(start, finish)}.")


@app.get("/weekly/{start}.pdf")
def weekly_file(start: str, request: Request = Depends(user)):
    try:
        found = weekly.pdf_of(dt.date.fromisoformat(start))
    except ValueError:
        found = None
    if not found:
        raise HTTPException(404)
    return download(found[1], found[0], "application/pdf")
