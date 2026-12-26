"""Sends the daily summary and the weekly report to Telegram, in the same words and as the same PDFs as on the dashboard.
Only the worker calls Telegram, from one thread. The dashboard reads what the worker saved."""
import collections
import datetime as dt
import logging
import re
import secrets
import time

import httpx

from . import config, db, export, groq, summary, weekly

log = logging.getLogger("telegram")
# The token is part of every address. httpx writes addresses to its log and into its errors, so neither may get out
logging.getLogger("httpx").setLevel(logging.WARNING)
API = "https://api.telegram.org"
LIMIT = 4096          # letters in one message, as Telegram counts them (UTF-16)
TRIES = 3             # for a message that Telegram refuses, or that may have arrived although no answer came
WEEKLY_DAYS = 2       # an older report is not sent any more
CONNECTED = "Connected. The daily summary and the weekly report will arrive here."
DISCONNECTED = "Disconnected. Nothing more will be sent here."
NOTES = {
    "token": "Telegram did not accept TELEGRAM_BOT_TOKEN. Check the token in the settings.",
    "copy": "Another program is using this bot, so no chat can be connected right now.",
    "away": "Telegram cannot be reached right now. ChinaLens keeps trying.",
}
_waits = {}                         # what to leave alone for now: (until, failures so far)
_tries = collections.Counter()      # by chat, item and part
_name = ""                          # of the bot, once Telegram has answered


class Failed(Exception):
    """A request that did not work. Holds only Telegram's own description, never the address."""
    def __init__(self, status, text, wait=0, new_id=None, unsure=False):
        super().__init__(text)
        self.status, self.wait, self.new_id, self.unsure = status, wait, new_id, unsure
        self.gone = status == 403 or status == 400 and "chat not found" in text.lower()


class BadToken(Exception):
    pass


def enabled():
    return bool(config.TELEGRAM_BOT_TOKEN)


# ---- for the Runs page ----
def for_page():
    """What the Runs page shows, or None without a token."""
    if not enabled():
        return None
    kind, name, code = (db.setting(k, "") for k in ("telegram_note", "telegram_bot", "telegram_code"))
    return {"note": f"{NOTES[kind]} {groq.CONTACT}" if kind in NOTES else None, "bot": name if code else "", "code": code,
            "chats": db.q("SELECT id, name FROM telegram_chats ORDER BY added_at, id")}


def disconnect(chat):
    """The name of the chat, or None when it was not connected."""
    r = db.one("DELETE FROM telegram_chats WHERE id = %s RETURNING name", (chat,))
    return r and r["name"]


# ---- requests ----
def due(key):
    return time.monotonic() >= _waits.get(key, (0, 0))[0]


def later(key, seconds=0):
    """Leave something alone for this long, or for longer after each failure: half a minute up to an hour."""
    failures = _waits.get(key, (0, 0))[1] + 1
    _waits[key] = (time.monotonic() + (seconds or min(30 * 2 ** min(failures - 1, 10), 3600)), failures)


def call(method, body=None, file=None):
    """One request. Raises Failed or BadToken, never anything from httpx."""
    token = config.TELEGRAM_BOT_TOKEN
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):  # pasted wrongly: it could not even be sent
        raise BadToken
    try:
        r = httpx.post(f"{API}/bot{token}/{method}", timeout=120 if file else 30,
                       **({"data": body, "files": {"document": (*file, "application/pdf")}} if file else {"json": body or {}}))
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.WriteError, httpx.WriteTimeout) as e:
        raise Failed(0, type(e).__name__) from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:  # Telegram may have had the request
        raise Failed(0, type(e).__name__, unsure=True) from None
    try:
        data = r.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    if r.status_code == 200 and data.get("ok"):
        return data.get("result")
    if r.status_code in (401, 404):  # 404: there is no bot with such a token
        raise BadToken
    more = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}
    text = f"HTTP {r.status_code} {data.get('description') or ''}"[:300].replace(token, "(token)")
    raise Failed(r.status_code, text, more.get("retry_after") or 0, more.get("migrate_to_chat_id"))


def write(chat, text):
    call("sendMessage", {"chat_id": chat, "text": text, "link_preview_options": {"is_disabled": True}})


# ---- connecting chats ----
def new_code(old):
    """Replace the code of the link. False when it is not the current one any more."""
    return bool(db.one("UPDATE settings SET value = %s WHERE key = 'telegram_code' AND value = %s RETURNING key", (secrets.token_urlsafe(32), old)))


def name_of(chat):
    name = chat.get("title") or " ".join(str(chat[k]) for k in ("first_name", "last_name") if chat.get(k)) or chat.get("username") or ""
    return " ".join(str(name).encode("utf-8", "ignore").decode().replace("\x00", "").split())[:100] or "Unnamed chat"


def move(old, new):
    """A group that becomes a supergroup gets another number. What it was sent goes with it."""
    with db.pool.connection() as c, c.transaction():
        c.execute("INSERT INTO telegram_chats (id, name, added_at) SELECT %s, name, added_at FROM telegram_chats WHERE id = %s ON CONFLICT DO NOTHING", (new, old))
        c.execute("""INSERT INTO telegram_sent (chat, item, part, at) SELECT c.id, s.item, s.part, s.at FROM telegram_sent s, telegram_chats c
                     WHERE s.chat = %s AND c.id = %s ON CONFLICT DO NOTHING""", (old, new))
        c.execute("DELETE FROM telegram_chats WHERE id = %s", (old,))


def handle(message):
    """Only the code from the Runs page opens the bot to a chat. Everybody else gets no answer at all."""
    chat = message["chat"]
    if message.get("migrate_to_chat_id"):
        return move(chat["id"], message["migrate_to_chat_id"])
    m = re.fullmatch(r"/(start|stop)(?:@(\w+))?(?:\s+(\S+))?\s*", message.get("text") or "")
    if not m or m[2] and m[2].lower() != _name.lower():  # in a group, a command may be for another bot
        return
    if m[1] == "stop":
        if disconnect(chat["id"]) is None:
            return
        reply = DISCONNECTED
    else:
        code = db.setting("telegram_code", "")
        if not code or not secrets.compare_digest((m[3] or "").encode("utf-8", "replace"), code.encode()) or not new_code(code):
            return
        db.q("INSERT INTO telegram_chats (id, name) VALUES (%s, %s) ON CONFLICT (id) DO UPDATE SET name = excluded.name", (chat["id"], name_of(chat)))
        _waits.pop(chat["id"], None)
        reply = CONNECTED
    try:
        write(chat["id"], reply)
    except Failed as e:  # the chat is connected or gone all the same
        log.warning("reply: %s", e)


def save_note(kind):
    if db.setting("telegram_note", "") != kind:
        db.save_setting("telegram_note", kind)


def poll():
    """Read what was written to the bot since the last time."""
    global _name
    if not due("poll"):
        return
    offset = db.setting("telegram_offset", "")
    try:
        if not _name:
            name = call("getMe")["username"]
            db.q("INSERT INTO settings (key, value) VALUES ('telegram_code', %s) ON CONFLICT DO NOTHING", (secrets.token_urlsafe(32),))
            db.save_setting("telegram_bot", name)
            _name = name
        found = call("getUpdates", {"timeout": 0, "allowed_updates": ["message"], **({"offset": int(offset)} if offset else {})})
    except Failed as e:
        log.warning("reading messages: %s", e)
        later("poll", e.wait or (60 if e.status == 409 else 0))
        return save_note("copy" if e.status == 409 else "away")
    _waits.pop("poll", None)
    save_note("")
    for u in found:
        try:
            if u.get("message"):
                handle(u["message"])
        except BadToken:
            raise
        except Exception:  # one odd message must not come back for ever
            log.exception("message")
        db.save_setting("telegram_offset", u["update_id"] + 1)
    if offset and not found:
        # Everything before it is confirmed now. After a quiet week Telegram starts again at any number, perhaps a lower one
        db.save_setting("telegram_offset", "")


# ---- what to send ----
def now():
    return dt.datetime.now(config.TIMEZONE)


def text_of(title, lines):
    """The start of the PDF, in the same words (see export._tldr). None without a TL;DR."""
    if not lines:
        return None
    lines = [title, "", "TL;DR", *(f"{n}. {x}" if len(lines) > 1 else x for n, x in enumerate(lines, 1))]
    return "\n".join(export.printable(x).strip() if export.available() else x for x in lines)


def run_to_come():
    """Whether today's daily run has yet to bring most of the day's stories. After six hours it is not started any more (see worker.collector)."""
    h, m = map(int, config.RUN_AT.split(":"))
    start = now().replace(hour=h, minute=m, second=0, microsecond=0)
    return now() < start + dt.timedelta(hours=6) and not db.one("SELECT 1 FROM runs WHERE trigger = 'schedule' AND requested_at >= %s", (start,))


def dailies():
    """The summaries of yesterday and today that are finished, as they would be sent. On a busy day Groq's allowance runs out first:
    such a day stays "waiting" with a TL;DR of what was read, and that is its finished form."""
    p, out = summary.window(), []
    rows = db.q("""SELECT *, updated_at > now() - interval '2 hours' AS recent FROM summaries
                   WHERE state IN ('done', 'waiting') AND points <> '[]' AND day BETWEEN %s AND %s ORDER BY day""", (p["today"] - dt.timedelta(days=1), p["today"]))
    if not rows or not summary.ready(p):
        return []
    # A run that has just ended leaves the old "done" in place until its stories are read
    unread = {s["day"] for s in summary.unread(p)}
    for row in rows:
        day, shown = row["day"], summary._shown(row)
        if not shown["count"] or day == p["today"] and run_to_come():
            continue
        if not shown["brief"] if row["state"] == "waiting" else day in unread:
            continue
        if row["brief"] and not shown["brief"] and row["recent"]:  # a story was filtered out by hand: a new TL;DR is on its way
            continue
        out.append({"key": f"daily {day}", "day": day, "text": text_of(f"Daily summary: {export.day(day)}", shown["brief"]),
                    "make": lambda day=day: (f"chinalens-summary-{day}.pdf", summary.pdf_of(day)) if export.available() else None})
    return out


def weeklies():
    """Reports finished a short time ago. A report made again has a new time, and so is sent again. A new PDF layout keeps the time."""
    out = []
    for r in db.q("""SELECT start, report, finished_at FROM weekly WHERE state = 'done' AND report IS NOT NULL
                     AND finished_at > now() - make_interval(days => %s) ORDER BY start""", (WEEKLY_DAYS,)):
        if r["report"]["developments"]:
            title = f"Weekly summary: {export.period(r['start'], dt.date.fromisoformat(r['report']['finish']))}"
            out.append({"key": f"weekly {r['start']} {r['finished_at'].astimezone(dt.UTC):%Y-%m-%dT%H:%M:%S.%f}", "day": None,
                        "text": text_of(title, [x for x in r["report"]["brief"].split("\n") if x]), "make": lambda start=r["start"]: weekly.pdf_of(start)})
    return out


def file_of(item):
    """The PDF, made once for all chats. None when there is none, or for now."""
    if "file" not in item:
        item["file"] = None
        if due(item["key"]):
            try:
                item["file"] = item["make"]()
            except Exception:
                log.exception("PDF of %s", item["key"])
                later(item["key"])
    return item["file"] if item["file"] and item["file"][1] else None


def pieces(text):
    """Messages that are short enough, split between lines. A line that is too long by itself is split between words."""
    def size(x):
        return len(x.encode("utf-16-le")) // 2
    out = []
    for line in text.split("\n"):
        while size(line) > LIMIT:
            cut = line.encode("utf-16-le")[:LIMIT * 2].decode("utf-16-le", "ignore")
            cut = cut[:cut.rfind(" ") + 1] or cut
            out.append(cut.rstrip())
            line = line[len(cut):]
        if out and size(out[-1]) + 1 + size(line) <= LIMIT:
            out[-1] += "\n" + line
        else:
            out.append(line)
    return out


# ---- sending ----
def record(chat, item, part):
    # SELECT, because the chat may have been disconnected meanwhile
    db.q("INSERT INTO telegram_sent (chat, item, part) SELECT id, %s, %s FROM telegram_chats WHERE id = %s ON CONFLICT DO NOTHING", (item, part, chat))
    _tries.pop((chat, item, part), None)


def give(chat, item, sent):
    """Send what this chat does not have yet of an item. Each part is recorded at once, so that it is never repeated."""
    texts = pieces(item["text"]) if item["text"] else []
    for part, text in [("text" if n == 1 else f"text {n}", x) for n, x in enumerate(texts, 1)] + [("pdf", None)]:
        if (item["key"], part) in sent:
            continue
        file = None if text else file_of(item)
        if not text and not file:
            continue
        try:
            if text:
                write(chat, text)
            else:
                call("sendDocument", {"chat_id": str(chat)}, file)
        except Failed as e:
            log.warning("sending the %s of %s: %s", part, item["key"], e)
            if e.new_id or e.gone:
                raise
            key = (chat, item["key"], part)
            if e.unsure or 400 <= e.status < 500 and e.status != 429:
                _tries[key] += 1
            if _tries[key] < TRIES:
                raise
            log.warning("the %s of %s is given up", part, item["key"])
        record(chat, item["key"], part)


def deliver():
    chats = [c for c in db.q("SELECT id, added_at FROM telegram_chats ORDER BY added_at, id") if due(c["id"])]
    if not chats:
        return
    days, reports, today = dailies(), weeklies(), f"daily {summary.today()}"
    for c in chats:
        sent = {(r["item"], r["part"]) for r in db.q("SELECT item, part FROM telegram_sent WHERE chat = %s", (c["id"],))}
        # A chat connected today starts with the latest summary, not with yesterday's as well
        newest, joined = any(k == today for k in [i["key"] for i in days] + [k for k, _ in sent]), c["added_at"].astimezone(config.TIMEZONE).date()
        try:
            for item in [i for i in days if i["key"] == today or not newest or i["day"] >= joined] + reports:
                give(c["id"], item, sent)
            _waits.pop(c["id"], None)
        except Failed as e:  # the other chats go on
            if e.new_id:
                move(c["id"], e.new_id)
            elif e.gone:
                log.warning("a chat is removed, because it cannot be written to any more")
                disconnect(c["id"])
            else:
                later(c["id"], e.wait)


def step():
    """Read new messages, then send what is due. Without a token, nothing."""
    global _name
    if not enabled() or not due("token"):
        return
    db.load_categories()
    try:
        poll()
        deliver()
    except BadToken:
        log.warning("Telegram did not accept TELEGRAM_BOT_TOKEN")
        _name = ""  # asked for again, because the token may belong to another bot by then
        db.save_setting("telegram_bot", "")
        save_note("token")
        later("token", 900)
