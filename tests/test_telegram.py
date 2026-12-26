"""Telegram, with a fake one behind the real httpx, so that its log lines and errors are tested too. Nothing is sent."""
import datetime as dt
import json
import logging
import re
import types

import httpx
import pytest
from fastapi.testclient import TestClient
from test_core import close_pool, fresh  # noqa: F401  (fixtures)

from app import config, db, export, summary, telegram, translate, web, worker

TOKEN = "123456:AAsecret_test-token"
ME, GROUP, OTHER = 1001, -5001, 1002
START, SUNDAY = dt.date(2026, 12, 14), dt.date(2026, 12, 20)


def no(status, text, **parameters):
    return httpx.Response(status, json={"ok": False, "error_code": status, "description": text, "parameters": parameters})


class Fake:
    def __init__(self):
        self.now, self.updates, self.sent, self.calls, self.replies, self.offsets = 1000.0, [], [], [], {}, []

    def __call__(self, _transport, request):
        path = request.url.path
        assert request.url.host == "api.telegram.org" and path.startswith(f"/bot{TOKEN}/")
        method, body = path.rsplit("/", 1)[1], request.read()
        self.calls.append(method)
        if method == "sendDocument":
            part = {m[1].decode(): m[2] for m in re.finditer(rb'name="(\w+)"[^\r]*(?:\r\n[^\r]+)*\r\n\r\n(.*?)\r\n--', body, re.S)}
            chat, what = int(part["chat_id"]), (re.search(rb'filename="([^"]+)"', body)[1].decode(), part["document"])
        else:
            data = json.loads(body)
            chat, what = data.get("chat_id"), data.get("text")
            assert "parse_mode" not in data
        waiting = self.replies.get(chat or method, [])
        reply = waiting.pop(0) if waiting else None
        if isinstance(reply, Exception):
            raise reply
        if reply:
            return reply
        if method == "getMe":
            result = {"id": 1, "username": "ChinaLensTestBot"}
        elif method == "getUpdates":
            assert data["allowed_updates"] == ["message"]
            offset = data.get("offset")
            self.offsets.append(offset)
            self.updates = [u for u in self.updates if not offset or u["update_id"] >= offset]
            result = list(self.updates)
        else:
            self.sent.append((chat, what))
            result = {}
        return httpx.Response(200, text=json.dumps({"ok": True, "result": result}))  # escaped, as Telegram does

    def says(self, text, chat=ME, n=[0], **more):
        n[0] += 1
        who = {"id": chat, "type": "group", "title": "News <group>"} if chat < 0 else {"id": chat, "type": "private", "first_name": "Uma", "last_name": "Rao"}
        self.updates.append({"update_id": n[0], "message": {"chat": who, "text": text, **more}})
        telegram.step()

    def take(self):
        out, self.sent = self.sent, []
        return out


@pytest.fixture()
def bot(fresh, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    f = Fake()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda transport, request: f(transport, request))
    monkeypatch.setattr(telegram, "time", types.SimpleNamespace(monotonic=lambda: f.now))
    monkeypatch.setattr(telegram, "_name", "")
    monkeypatch.setattr(telegram, "run_to_come", lambda: False)
    monkeypatch.setattr(translate, "available", lambda: False)
    monkeypatch.setattr(export, "available", lambda: True)
    monkeypatch.setattr(export, "printable", lambda x: x)
    monkeypatch.setattr(summary, "pdf_of", lambda day: b"%PDF daily " + str(day).encode())
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", TOKEN)
    telegram._waits.clear()
    telegram._tries.clear()
    yield f
    telegram._waits.clear()
    telegram._tries.clear()
    assert TOKEN not in caplog.text and "AAsecret" not in caplog.text
    assert not db.one("SELECT 1 FROM settings WHERE value LIKE '%%AAsecret%%'")


@pytest.fixture()
def site(bot):
    with TestClient(web.app) as c:
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        yield c


def code():
    return db.setting("telegram_code", "")


def chats():
    return [r["id"] for r in db.q("SELECT id FROM telegram_chats ORDER BY added_at, id")]


def connect(*ids):
    for i in ids:
        db.q("INSERT INTO telegram_chats (id, name, added_at) VALUES (%s, %s, now() - interval '9 days')", (i, f"Chat {i}"))


def daily(ago=0, brief="The navy sailed.\nThe army drilled.", state="done", category="military"):
    day = summary.today() - dt.timedelta(days=ago)
    seen = dt.datetime.combine(day, dt.time(12), config.TIMEZONE)
    sid = db.one("INSERT INTO stories (status, category, first_seen) VALUES ('relevant', %s, %s) RETURNING id", (category, seen))["id"]
    db.q("INSERT INTO summary_reads (story_id, day, outcome) VALUES (%s, %s, 'read')", (sid, day))
    db.q("INSERT INTO summaries (day, state, brief, brief_points, brief_style, points) VALUES (%s, %s, %s, '{0}', 2, %s)",
         (day, state, brief, json.dumps([{"category": category, "text": "The navy sailed.", "story_ids": [sid]}])))
    return day, sid


def daily_text(day):
    return f"Daily summary: {export.day(day)}\n\nTL;DR\n1. The navy sailed.\n2. The army drilled."


def daily_file(day):
    return f"chinalens-summary-{day}.pdf", b"%PDF daily " + str(day).encode()


def report(developments=1, brief="The navy sailed.", state="done", ago="1 hour"):
    found = [{"category": "diplomatic", "date": str(START), "text": "x", "story_ids": [1]}] * developments
    db.q("""INSERT INTO weekly (start, finish, state, report, pdf, finished_at) VALUES (%s, %s, %s, %s, 'weekly file', now() - %s::interval)
            ON CONFLICT (start) DO UPDATE SET state = excluded.state, finished_at = excluded.finished_at""",
         (START, SUNDAY, state, json.dumps({"brief": brief, "developments": found, "connections": [], "finish": str(SUNDAY)}), ago))


WEEKLY = ["Weekly summary: from 14 December 2026 to 20 December 2026\n\nTL;DR\nThe navy sailed.",
          ("chinalens-weekly-2026-12-14-to-2026-12-20.pdf", b"weekly file")]


# ---- connecting ----
def test_only_the_right_code_connects_and_only_once(bot):
    telegram.step()
    first = code()
    assert len(first) == 43 and re.fullmatch(r"[\w-]+", first) and db.setting("telegram_bot", "") == "ChinaLensTestBot"
    for text in ("hello", "/start", "/start wrong", "/start ключ", "/start \ud800", f"{first}", f"/start {first}x", "/stop", "/start@OtherBot " + first, None):
        bot.says(text, OTHER)
    assert chats() == [] and bot.take() == [] and code() == first
    bot.says(f"/start {first}")
    assert chats() == [ME] and bot.take() == [(ME, telegram.CONNECTED)] and code() != first
    assert db.one("SELECT name FROM telegram_chats")["name"] == "Uma Rao"
    bot.says(f"/start {first}", OTHER)
    assert chats() == [ME] and bot.take() == []


def test_two_chats_with_the_same_code(bot):
    telegram.step()
    bot.updates = [{"update_id": 10**6 + n, "message": {"chat": {"id": c, "title": "\ud800\x00 "}, "text": f"/start {code()}"}} for n, c in enumerate((ME, OTHER))]
    telegram.step()
    assert chats() == [ME] and db.one("SELECT name FROM telegram_chats")["name"] == "Unnamed chat"


def test_an_empty_code_opens_nothing(bot):
    telegram.step()
    db.save_setting("telegram_code", "")
    bot.says("/start")
    bot.says("/start  ")
    assert chats() == []


def test_a_group_and_stop(bot):
    telegram.step()
    bot.says(f"/start@chinalenstestbot {code()}", GROUP)
    assert chats() == [GROUP] and bot.take() == [(GROUP, telegram.CONNECTED)]
    bot.says("/stop@OtherBot", GROUP)
    assert chats() == [GROUP]
    bot.says("/stop@ChinaLensTestBot", GROUP)
    assert chats() == [] and bot.take() == [(GROUP, telegram.DISCONNECTED)]


def test_messages_are_read_once(bot):
    telegram.step()
    bot.says("hello")
    last = bot.updates[-1]["update_id"]
    assert db.setting("telegram_offset", "") == str(last + 1)
    telegram.step()
    assert db.setting("telegram_offset", "") == ""  # the numbers may start lower after a quiet week
    telegram.step()
    assert bot.offsets[-2:] == [last + 1, None]


def test_an_odd_message_does_not_come_back(bot):
    telegram.step()
    bot.updates = [{"update_id": 10**6, "message": {}}, {"update_id": 10**6 + 1}, {"update_id": 10**6 + 2, "message": {"chat": {"id": ME}, "text": f"/start {code()}"}}]
    telegram.step()
    assert chats() == [ME] and db.setting("telegram_offset", "") == str(10**6 + 3)


# ---- the page ----
def test_page_and_disconnect(site, bot):
    assert "The bot is being contacted." in site.get("/runs").text
    telegram.step()
    n = len(bot.calls)
    page = site.get("/runs").text
    assert f'href="https://t.me/ChinaLensTestBot?start={code()}"' in page and f"?startgroup={code()}" in page and "being contacted" not in page
    bot.says(f"/start {code()}", GROUP)
    page = site.get("/runs").text
    assert "News &lt;group&gt;" in page and TOKEN not in page
    csrf = page.split('name="csrf" value="')[1].split('"')[0]
    assert site.post("/runs/telegram", data={"chat": GROUP}).status_code == 403 and chats() == [GROUP]
    calls = len(bot.calls)
    assert "is disconnected. Nothing more is sent there." in site.post("/runs/telegram", data={"csrf": csrf, "chat": GROUP}).text and chats() == []
    assert "already disconnected" in site.post("/runs/telegram", data={"csrf": csrf, "chat": GROUP}).text
    assert len(bot.calls) == calls and n < calls  # the page never calls Telegram
    with TestClient(web.app) as c:
        assert c.post("/runs/telegram", data={"chat": GROUP}, follow_redirects=False).headers["location"] == "/login"


def test_nothing_without_a_token(site, bot, monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "")
    connect(ME)
    daily()
    telegram.step()
    assert not bot.calls and "Telegram" not in site.get("/runs").text.split("<main")[1].split("</main>")[0]


# ---- sending ----
def test_the_daily_summary_is_sent_once(bot):
    connect(ME, OTHER)
    day, _ = daily()
    old, _ = daily(1)
    daily(2)
    telegram.step()
    expected = [daily_text(old), daily_file(old), daily_text(day), daily_file(day)]
    assert bot.take() == [(c, x) for c in (ME, OTHER) for x in expected]
    db.q("UPDATE summaries SET brief = 'Written again.', updated_at = now()")
    telegram.step()
    assert bot.take() == []


def test_a_new_chat_gets_only_the_latest(bot):
    day, _ = daily()
    old, _ = daily(1)
    db.q("INSERT INTO telegram_chats (id) VALUES (%s)", (ME,))
    telegram.step()
    telegram.step()
    assert bot.take() == [(ME, daily_text(day)), (ME, daily_file(day))]
    db.q("DELETE FROM summaries WHERE day = %s", (day,))
    db.q("INSERT INTO telegram_chats (id) VALUES (%s)", (OTHER,))
    telegram.step()
    assert bot.take() == [(OTHER, daily_text(old)), (OTHER, daily_file(old))]


def test_waits_until_the_day_is_complete(bot, monkeypatch):
    connect(ME)
    day, sid = daily()
    run = db.one("INSERT INTO runs (trigger, state) VALUES ('manual', 'running') RETURNING id")["id"]
    telegram.step()
    db.q("UPDATE runs SET state = 'done' WHERE id = %s", (run,))
    new = db.one("INSERT INTO stories (status, category) VALUES ('relevant', 'economic') RETURNING id")["id"]  # not read yet, although the day still says done
    telegram.step()
    db.q("UPDATE stories SET status = 'rejected' WHERE id = %s", (new,))
    db.q("UPDATE summaries SET state = 'writing'")
    telegram.step()
    db.q("UPDATE summaries SET state = 'done'")
    monkeypatch.setattr(telegram, "run_to_come", lambda: True)
    telegram.step()
    assert bot.take() == []
    monkeypatch.setattr(telegram, "run_to_come", lambda: False)
    db.q("UPDATE stories SET status = 'rejected' WHERE id = %s", (sid,))  # nothing left to show
    telegram.step()
    assert bot.take() == []
    db.q("UPDATE stories SET status = 'relevant' WHERE id = %s", (sid,))
    telegram.step()
    assert len(bot.take()) == 2


@pytest.mark.parametrize("ago", (0, 1))
def test_a_day_with_more_stories_than_the_allowance(bot, monkeypatch, ago):
    connect(ME)
    day, sid = daily(ago, state="waiting")
    seen = dt.datetime.combine(day, dt.time(13), config.TIMEZONE)
    db.q("INSERT INTO stories (status, category, first_seen) VALUES ('relevant', 'economic', %s)", (seen,))  # left unread
    db.q("UPDATE summaries SET state = 'writing'")
    telegram.step()
    db.q("UPDATE summaries SET state = 'waiting', brief = ''")
    telegram.step()
    db.q("UPDATE summaries SET brief = %s", ("The navy sailed.\nThe army drilled.",))
    run = db.one("INSERT INTO runs (trigger, state) VALUES ('manual', 'running') RETURNING id")["id"]
    telegram.step()
    db.q("UPDATE runs SET state = 'done' WHERE id = %s", (run,))
    if not ago:
        monkeypatch.setattr(telegram, "run_to_come", lambda: True)
        telegram.step()
        monkeypatch.setattr(telegram, "run_to_come", lambda: False)
    assert bot.take() == []
    telegram.step()
    assert bot.take() == [(ME, daily_text(day)), (ME, daily_file(day))]
    telegram.step()
    db.q("INSERT INTO summary_reads (story_id, day, outcome) SELECT id, %s, 'read' FROM stories WHERE id <> %s", (day, sid))
    db.q("UPDATE summaries SET state = 'done', brief = 'Written again.', updated_at = now()")  # the rest was read later
    telegram.step()
    assert bot.take() == []


def test_the_daily_run_is_waited_for(fresh, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "RUN_AT", "05:00")
    today = dt.datetime.now(config.TIMEZONE).replace(hour=0, minute=30, second=0, microsecond=0)
    for hour, expected in ((0, True), (5, True), (10, True), (11, False)):
        monkeypatch.setattr(telegram, "now", lambda hour=hour: today.replace(hour=hour))
        assert telegram.run_to_come() is expected
    db.q("INSERT INTO runs (trigger, state, requested_at) VALUES ('schedule', 'done', %s)", (today.replace(hour=5),))
    monkeypatch.setattr(telegram, "now", lambda: today.replace(hour=6))
    assert telegram.run_to_come() is False


def test_without_a_tldr_only_the_pdf(bot):
    connect(ME)
    day, _ = daily(brief="")
    telegram.step()
    assert bot.take() == [(ME, daily_file(day))]


def test_a_failed_pdf_does_not_repeat_the_text(bot, monkeypatch):
    connect(ME, OTHER)
    day, _ = daily()
    good = summary.pdf_of
    monkeypatch.setattr(summary, "pdf_of", lambda day: 1 / 0)
    report()
    telegram.step()
    assert bot.take() == [(c, x) for c in (ME, OTHER) for x in (daily_text(day), *WEEKLY)]
    monkeypatch.setattr(summary, "pdf_of", good)
    telegram.step()
    assert bot.take() == []
    bot.now += 31
    bot.replies[ME] = [no(500, "Internal Server Error")]
    telegram.step()
    assert bot.take() == [(OTHER, daily_file(day))]
    telegram._waits.clear()  # as after a restart
    telegram.step()
    assert bot.take() == [(ME, daily_file(day))]


def test_the_weekly_report(bot):
    connect(ME)
    report()
    telegram.step()
    telegram.step()
    assert bot.take() == [(ME, x) for x in WEEKLY]
    db.q("UPDATE weekly SET pdf = 'new layout'")
    telegram.step()
    assert bot.take() == []
    report(state="queued")
    telegram.step()
    report(state="failed", ago="0 hours")
    telegram.step()
    assert bot.take() == []
    report(ago="0 hours")  # made again
    telegram.step()
    assert [x for _, x in bot.take()] == [WEEKLY[0], (WEEKLY[1][0], b"new layout")]


@pytest.mark.parametrize("kw", ({"developments": 0}, {"ago": "3 days"}))
def test_empty_and_old_reports_are_not_sent(bot, kw):
    connect(ME)
    report(**kw)
    telegram.step()
    assert bot.take() == []


def test_long_text(bot):
    lines = [f"Line {n} " + "word " * 300 + "end." for n in range(8)]
    text = telegram.text_of("Title", lines)
    parts = telegram.pieces(text)
    assert "\n".join(parts) == text and len(parts) > 2 and all(len(p) <= 4096 for p in parts) and all(p.startswith(f"{p[0]}. Line") for p in parts[1:])
    parts = telegram.pieces("word " * 2000 + "end")
    assert " ".join(parts) == "word " * 2000 + "end" and all(len(p) <= 4096 for p in parts)
    parts = telegram.pieces("\U00020000" * 5000)  # one letter that Telegram counts as two
    assert [len(p) for p in parts] == [2048, 2048, 904]
    connect(ME)
    daily(brief="\n".join(lines))
    telegram.step()
    assert len(bot.take()) == 5 and db.one("SELECT 1 FROM telegram_sent WHERE part = 'text 2'")


# ---- trouble ----
@pytest.mark.parametrize("reply", (no(403, "Forbidden: bot was blocked by the user"), no(400, "Bad Request: chat not found")))
def test_a_lost_chat_is_removed(bot, reply):
    connect(ME, OTHER)
    daily()
    bot.replies[ME] = [reply]
    telegram.step()
    assert chats() == [OTHER] and [c for c, _ in bot.take()] == [OTHER, OTHER]


def test_a_group_with_a_new_number(bot):
    connect(GROUP)
    day, _ = daily()
    bot.replies[GROUP] = [None, no(400, "Bad Request: group chat was upgraded to a supergroup chat", migrate_to_chat_id=-1009)]
    telegram.step()
    telegram.step()
    assert chats() == [-1009] and bot.take() == [(GROUP, daily_text(day)), (-1009, daily_file(day))]
    bot.says(None, -1009, migrate_to_chat_id=-1010)
    telegram.step()
    assert chats() == [-1010] and bot.take() == []


def test_too_many_requests(bot):
    connect(ME, OTHER)
    daily()
    bot.replies[ME] = [no(429, "Too Many Requests: retry after 77", retry_after=77)]
    telegram.step()
    assert {c for c, _ in bot.take()} == {OTHER}
    bot.now += 76
    telegram.step()
    assert bot.take() == []
    bot.now += 2
    telegram.step()
    assert [c for c, _ in bot.take()] == [ME, ME]


def test_growing_waits_and_no_endless_repeats(bot):
    connect(ME)
    day, _ = daily()
    bot.replies[ME] = [httpx.ConnectError(f"https://api.telegram.org/bot{TOKEN}/x")] * 5 + [httpx.ReadTimeout("slow")] * 3
    tried = []
    for _ in range(9000):
        n = len(bot.replies[ME])
        telegram.step()
        if len(bot.replies[ME]) < n:
            tried.append(bot.now)
        bot.now += 5
        if bot.sent:
            break
    gaps = [b - a for a, b in zip(tried, tried[1:])]
    assert gaps == sorted(gaps) and gaps[0] == 30 and gaps[4] == 480 and len(tried) == 8
    assert bot.take() == [(ME, daily_file(day))]  # the text may have arrived three times, and is not sent a fourth


def test_a_refused_message_does_not_block_the_next(bot):
    connect(ME)
    daily()
    report()
    bot.replies[ME] = [no(400, "Bad Request: message text is empty")] * 3
    for _ in range(3):
        telegram.step()
        bot.now += 4000
    assert [x for _, x in bot.take()][1:] == WEEKLY


@pytest.mark.parametrize("reply", (no(401, "Unauthorized"), no(404, "Not Found")))
def test_a_wrong_token(site, bot, reply):
    connect(ME)
    bot.replies["getMe"] = [reply]
    telegram.step()
    page = site.get("/runs").text
    assert "Telegram did not accept TELEGRAM_BOT_TOKEN. Check the token in the settings. Contact Ujjwal &lt;3" in page
    assert "t.me" not in page and reply.json()["description"] not in page and "Chat 1001" in page
    bot.now += 890
    telegram.step()
    assert len(bot.calls) == 1
    bot.now += 11
    telegram.step()
    page = site.get("/runs").text
    assert "did not accept" not in page and "t.me/ChinaLensTestBot" in page


def test_a_token_that_cannot_be_sent(bot, monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "123:abc…\nx")
    telegram.step()
    assert not bot.calls and db.setting("telegram_note", "") == "token"


def test_another_copy_and_an_outage(site, bot):
    connect(ME)
    daily()
    bot.replies["getUpdates"] = [no(409, "Conflict: terminated by other getUpdates request"), httpx.ReadError(TOKEN), httpx.Response(200, text="<html>")]
    telegram.step()
    assert len(bot.take()) == 2  # sending goes on
    page = site.get("/runs").text
    assert "Another program is using this bot, so no chat can be connected right now. Contact Ujjwal &lt;3" in page and "Conflict" not in page
    bot.now += 59
    telegram.step()
    assert bot.calls.count("getUpdates") == 1
    for _ in range(2):
        bot.now += 3600
        telegram.step()
        assert "Telegram cannot be reached right now. ChinaLens keeps trying. Contact Ujjwal &lt;3" in site.get("/runs").text
    bot.now += 3600
    telegram.step()
    assert "Contact Ujjwal" not in site.get("/runs").text


def test_errors_hold_no_token(bot):
    for error in (httpx.ConnectError(TOKEN), httpx.ReadTimeout(TOKEN), httpx.RemoteProtocolError(TOKEN), no(400, f"bad {TOKEN}")):
        bot.replies["getMe"] = [error]
        with pytest.raises(telegram.Failed) as e:
            telegram.call("getMe")
        assert TOKEN not in str(e.getrepr(style="native")) and TOKEN not in repr(e.value)


def test_the_worker_goes_on_after_an_error(monkeypatch):
    class Stop(BaseException):
        pass
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            raise Stop
    monkeypatch.setattr(worker, "time", types.SimpleNamespace(sleep=sleep))
    replies = [1, 0]
    monkeypatch.setattr(telegram, "step", lambda: 1 / replies.pop(0))
    with pytest.raises(Stop):
        worker.messaging()
    assert waits == [5, 300]


@pytest.mark.skipif(not export.available(), reason="the font is not in models/ (run models/get.py)")
def test_the_words_are_those_of_the_pdf(fresh, monkeypatch):  # noqa: F811
    import io

    from pypdf import PdfReader
    monkeypatch.setattr(translate, "available", lambda: False)
    monkeypatch.setattr(telegram, "run_to_come", lambda: False)
    daily(brief="The ő navy 🚢 sailed.\nThe army drilled.")
    item = telegram.dailies()[0]
    name, pdf = item["make"]()
    words = " ".join(PdfReader(io.BytesIO(pdf)).pages[0].extract_text().split())
    assert name.endswith(".pdf") and words.startswith(" ".join(item["text"].split())) and "🚢" not in item["text"]
