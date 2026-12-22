"""The dashboard."""
import csv
import datetime as dt
import hashlib
import hmac
import io
import json
import pathlib
import secrets
import time
from contextlib import asynccontextmanager
from urllib.parse import urlencode, urlsplit

import psycopg
from fastapi import Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import config, db, export as exporter, rsshub, translate
from .fetch import FetchError, clean_url

HERE = pathlib.Path(__file__).parent
if len(config.DASHBOARD_PASSWORD) < 10 or len(config.SECRET_KEY) < 32:
    raise SystemExit("Set DASHBOARD_PASSWORD (10+ characters) and SECRET_KEY (32+ characters) in .env")


@asynccontextmanager
async def lifespan(_):
    db.pool.open(wait=True, timeout=60)
    db.init()
    yield
    db.pool.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, https_only=config.COOKIE_SECURE,
                   same_site="lax", max_age=14 * 86400)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
T = Jinja2Templates(directory=HERE / "templates")
T.env.globals.update(CATEGORIES=config.CATEGORIES, KW_CATEGORIES=config.KEYWORD_CATEGORIES, STRENGTHS=config.STRENGTHS, KINDS=config.KINDS, ai_on=bool(config.ANTHROPIC_API_KEY),
                     mt_on=translate.available(), mt_limit=config.MAX_TRANSLATE_CHARS, pdf_on=exporter.available(),
                     css_version=hashlib.sha256((HERE / "static/style.css").read_bytes()).hexdigest()[:10])  # browsers fetch a changed file at once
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
    return r


class LoginNeeded(Exception):
    pass


@app.exception_handler(LoginNeeded)
async def to_login(request, _):
    return RedirectResponse("/login", 303)


def user(request: Request):
    if not request.session.get("in"):
        raise LoginNeeded
    return request


def posted(request: Request, csrf: str = Form("")):
    user(request)
    if not hmac.compare_digest(csrf.encode(), request.session.get("csrf", "-").encode()):
        raise HTTPException(403, "This form has expired. Go back, reload the page and try again.")
    return request


def page(request, name, **ctx):
    ctx["csrf"] = request.session.get("csrf", "")
    ctx["flash"] = request.session.pop("flash", None)
    return T.TemplateResponse(request, name, ctx)


def back(request, to, message=None):
    if message:
        request.session["flash"] = message
    return RedirectResponse(to, 303)


# ---- login ----
_fails: dict[str, list[float]] = {}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return page(request, "login.html", error=None)


@app.post("/login")
def login(request: Request, password: str = Form("")):
    ip, now = request.client.host if request.client else "?", time.time()
    recent = _fails[ip] = [t for t in _fails.get(ip, []) if now - t < 900]
    everyone = _fails["all"] = [t for t in _fails.get("all", []) if now - t < 900]
    if len(recent) >= 8 or len(everyone) >= 100:
        return T.TemplateResponse(request, "login.html", {"error": "Too many attempts. Try again in 15 minutes."}, 429)
    if not hmac.compare_digest(password.encode(), config.DASHBOARD_PASSWORD.encode()):
        recent.append(now)
        everyone.append(now)
        return T.TemplateResponse(request, "login.html", {"error": "That password is not right."}, 401)
    _fails.pop(ip, None)
    request.session.clear()
    request.session.update({"in": True, "csrf": secrets.token_urlsafe(24)})
    return RedirectResponse("/", 303)


@app.post("/logout")
def logout(request: Request = Depends(posted)):
    request.session.clear()
    return RedirectResponse("/login", 303)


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
    return page(request, "report.html", groups=x["groups"], export_link=export_link, total=len(stories) if category in config.CATEGORIES else sum(counts.values()),
                shown=len(stories), days=days, chosen=chosen, f=f, link=link, views=VIEWS, waiting=waiting,
                review=review, last=last, sources=names, applied=applied,
                overview=overview(kind, source, text, view, days[0] if days else None), tab="report")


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
@app.get("/keywords", response_class=HTMLResponse)
def keywords(request: Request = Depends(user), category: str = "", text: str = "", state: str = "on",
             edit: int = 0):
    like = "%" + text.strip() + "%"
    rows = db.q("""SELECT * FROM keywords WHERE (%s = '' OR category = %s) AND (en ILIKE %s OR zh ILIKE %s)
                   AND (%s OR enabled = %s) ORDER BY lower(en)""",
                (category, category, like, like, state not in ("on", "off"), state == "on"))
    n = db.one("SELECT count(*) AS total, count(*) FILTER (WHERE enabled) AS on FROM keywords")
    return page(request, "keywords.html", rows=rows, n=n, category=category, text=text, state=state,
                editing=db.one("SELECT * FROM keywords WHERE id = %s", (edit,)), tab="keywords")


@app.post("/keywords")
def save_keyword(id: int = Form(0), en: str = Form(""), zh: str = Form(""), category: str = Form(...),
                 weight: int = Form(2), ignore: str = Form(""), request: Request = Depends(posted)):
    en, zh = " ".join(en.split())[:120], zh.strip()[:60]
    if not en or category not in config.KEYWORD_CATEGORIES or weight not in config.STRENGTHS:
        return back(request, "/keywords", "An English term and a category are needed.")
    try:
        if id:
            db.q("UPDATE keywords SET en=%s, zh=%s, category=%s, weight=%s, ignore=%s WHERE id=%s", (en, zh, category, weight, ignore.strip()[:500], id))
        else:
            db.q("INSERT INTO keywords (en, zh, category, weight, ignore) VALUES (%s,%s,%s,%s,%s)", (en, zh, category, weight, ignore.strip()[:500]))
    except psycopg.errors.UniqueViolation:
        return back(request, "/keywords?" + urlencode({"text": en, "state": "all"}), "That keyword is already in the list.")
    return back(request, "/keywords?" + urlencode({"text": en, "state": "all"}), "Saved. It applies from the next run.")


@app.post("/keywords/{kid}")
def toggle_keyword(kid: int, action: str = Form(...), request: Request = Depends(posted)):
    if action == "toggle":
        db.q("UPDATE keywords SET enabled = NOT enabled WHERE id = %s", (kid,))
    elif action == "delete":
        db.q("DELETE FROM keywords WHERE id = %s", (kid,))
    return back(request, "/keywords", "Saved. It applies from the next run.")


@app.get("/keywords.csv")
def export(request: Request = Depends(user)):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["english", "chinese", "category", "weight", "enabled", "ignore"])
    for k in db.q("SELECT * FROM keywords ORDER BY category, lower(en)"):
        # A leading ' stops spreadsheet programs from running a cell as a formula
        cell = [("'" + v if v[:1] in "=+-@" else v) if v else "" for v in (k["en"], k["zh"], k["ignore"])]
        w.writerow([*cell[:2], k["category"], k["weight"], str(k["enabled"]).lower(), cell[2]])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="keywords.csv"'})


@app.post("/keywords-import")
def import_csv(file: UploadFile, request: Request = Depends(posted)):
    try:
        rows = list(csv.DictReader(io.StringIO(file.file.read(2_000_000).decode("utf-8-sig"))))
    except (UnicodeDecodeError, csv.Error):
        return back(request, "/keywords", "The file could not be read. Save it as CSV (UTF-8) and try again.")
    done = bad = 0
    for r in rows:
        en = " ".join((r.get("english") or "").split()).lstrip("'")[:120]
        cat, weight = (r.get("category") or "").strip(), (r.get("weight") or "2").strip()
        if not en or cat not in config.KEYWORD_CATEGORIES or weight not in ("0", "1", "2"):
            bad += 1
            continue
        db.q("""INSERT INTO keywords (en, zh, category, weight, enabled, ignore) VALUES (%s,%s,%s,%s,%s,coalesce(%s, ''))
                ON CONFLICT (lower(en)) DO UPDATE SET zh = excluded.zh, category = excluded.category,
                weight = excluded.weight, enabled = excluded.enabled, ignore = coalesce(%s, keywords.ignore)""",
             (en, (r.get("chinese") or "").strip().lstrip("'")[:60], cat, int(weight),
              (r.get("enabled") or "true").strip().lower() != "false", r.get("ignore"), r.get("ignore")))
        done += 1
    return back(request, "/keywords", f"{done} keywords added or updated" + (f", {bad} rows skipped." if bad else "."))


# ---- runs ----
@app.get("/runs", response_class=HTMLResponse)
def runs(request: Request = Depends(user)):
    rows = db.q("SELECT * FROM runs ORDER BY id DESC LIMIT 30")
    return page(request, "runs.html", rows=rows, busy=any(r["state"] in ("queued", "running") for r in rows),
                run_at=config.RUN_AT, tz=str(config.TIMEZONE), tab="runs")


@app.post("/runs")
def run_now(request: Request = Depends(posted)):
    if db.one("SELECT 1 FROM runs WHERE state IN ('queued', 'running')"):
        return back(request, "/runs", "A run is already in progress.")
    db.q("INSERT INTO runs (trigger) VALUES ('manual')")
    return back(request, "/runs", "Started.")
