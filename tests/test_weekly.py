"""The weekly report: when it is made, what may go into it, its page and its PDF. Groq's answers are made up here."""
import datetime as dt
import io
import json

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from test_core import close_pool, fresh  # noqa: F401  (fixtures)

from app import config, db, export, groq, web, weekly

START, SUNDAY, MONDAY = dt.date(2026, 12, 14), dt.date(2026, 12, 20), dt.date(2026, 12, 21)
needs_font = pytest.mark.skipif(not export.available(), reason="the font is not in models/ (run models/get.py)")


@pytest.fixture()
def clock(monkeypatch):
    def at(day, hour=12):
        monkeypatch.setattr(weekly, "now", lambda: dt.datetime.combine(day, dt.time(hour), config.TIMEZONE))
    at(MONDAY)
    return at


class Groq:
    """Answers from the input it is given. A queued reply comes first: an answer, or an exception to raise."""
    def __init__(self):
        self.asked, self.replies, self.connections = [], [], []

    def __call__(self, system, text, schema, purpose, max_tokens=2000):
        assert purpose == "weekly"
        assert sum(map(groq.tokens, (system, text, json.dumps(schema)))) + max_tokens <= config.GROQ_TPM
        kind = next(iter(schema["properties"])).replace("tldr", "brief")
        self.asked.append((kind, text))
        reply = self.replies.pop(0) if self.replies else None
        if isinstance(reply, Exception):
            raise reply
        db.q("INSERT INTO groq_calls (purpose, tokens) VALUES ('weekly', 3000)")
        lines = [json.loads(x) for x in text.split("\n")]
        return reply or {"developments": {"developments": [{"text": x["text"], "story_ids": x["stories"]} for x in lines]},
                         "brief": {"tldr": ["The navy sailed east of Taiwan."]}, "connections": {"connections": self.connections}}[kind]


@pytest.fixture()
def ai(fresh, clock, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "GROQ_API_KEY", "test")
    fake = Groq()
    monkeypatch.setattr(groq, "ask", fake)
    return fake


@pytest.fixture()
def site(ai):
    with TestClient(web.app) as c:
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        yield c


def story(title, day=START, category="military", body="Two ships sailed.", source="Global Times: Military", outlet=None, link=None, sid=None):
    seen = dt.datetime.combine(day, dt.time(9), config.TIMEZONE)
    sid = sid or db.one("INSERT INTO stories (status, category, published_on, first_seen) VALUES ('relevant', %s, %s, %s) RETURNING id", (category, day, seen))["id"]
    n = db.one("SELECT count(*) AS n FROM articles")["n"]
    db.q("""INSERT INTO articles (story_id, source_id, url, link, title, body, lang, published_on, text_hash, outlet)
            VALUES (%s, (SELECT id FROM sources WHERE name = %s), %s, %s, %s, %s, 'en', %s, %s, %s)""",
         (sid, source, f"https://e.cn/{n}", link or f"http://e.cn/{n}", title, body, day, str(n), outlet))
    return sid


def points(day, *found):
    db.q("INSERT INTO summaries (day, state, points) VALUES (%s, 'done', %s)",
         (day, json.dumps([{"category": c, "text": t, "story_ids": ids} for c, t, ids in found])))


def row(start=START):
    return db.one("SELECT * FROM weekly WHERE start = %s", (start,))


def work():
    n = 0
    while weekly.step():
        n += 1
        assert n < 40
    return row()


def make():
    assert weekly.request(START, SUNDAY)
    return work()


def daily_run(day, state="done"):
    db.q("INSERT INTO runs (trigger, state, requested_at) VALUES ('schedule', %s, %s)", (state, dt.datetime.combine(day, dt.time(5), config.TIMEZONE)))


def read(pdf):
    pages = PdfReader(io.BytesIO(bytes(pdf))).pages
    links = [a.get_object()["/A"]["/URI"] for p in pages for a in p.get("/Annots") or []]
    return " ".join(" ".join(p.extract_text() for p in pages).split()), links


def test_queued_once_after_the_monday_run(ai, clock):
    story("Drill", START)
    clock(SUNDAY)
    daily_run(SUNDAY)
    assert not weekly.step() and not row()  # the week is not over
    clock(MONDAY, 6)
    assert not weekly.step() and not row()  # Monday's run has not been
    daily_run(MONDAY, "running")
    assert not weekly.step() and not row()
    db.q("UPDATE runs SET state = 'failed'")
    r = work()
    assert (r["start"], r["finish"], r["state"], r["trigger"]) == (START, SUNDAY, "done", "schedule")
    n = len(ai.asked)
    for d in range(7):
        clock(MONDAY + dt.timedelta(days=d))
        daily_run(MONDAY + dt.timedelta(days=d))
        assert not weekly.step()
    assert len(ai.asked) == n and db.one("SELECT count(*) AS n FROM weekly")["n"] == 1


def test_catches_up_later_in_the_week(ai, clock):
    story("Drill", START)
    clock(MONDAY + dt.timedelta(days=2), 4)
    assert not weekly.step()  # before the daily run
    clock(MONDAY + dt.timedelta(days=2), 6)
    daily_run(MONDAY + dt.timedelta(days=2))
    assert work()["state"] == "done"


def test_a_computer_on_only_in_the_evening(ai, clock):
    story("Drill", START)
    clock(MONDAY, 10)
    assert not weekly.step()
    clock(MONDAY, 20)  # too late for the daily run, so there is nothing to wait for
    assert work()["state"] == "done"


def test_a_part_of_the_week_is_made_whole_on_monday(ai, clock):
    story("Drill", START)
    clock(SUNDAY)
    assert weekly.choices()[-1] == (START, SUNDAY) and weekly.choices()[0] == (START - dt.timedelta(7), START - dt.timedelta(1))
    clock(START)
    assert weekly.request(START, START)
    assert work()["report"]["finish"] == str(START)
    story("Later", SUNDAY)
    clock(MONDAY)
    daily_run(MONDAY)
    r = work()
    assert r["report"]["finish"] == str(SUNDAY) and len(r["report"]["developments"]) == 2 and r["trigger"] == "schedule"


def test_uses_points_and_falls_back_to_headlines(ai):
    a, b, gone = story("Alpha", START), story("Beta", START), story("Gamma", START)
    c = story("Delta drill", SUNDAY, "technological")
    db.q("UPDATE stories SET status = 'rejected' WHERE id = %s", (gone,))
    points(START, ("military", "Alpha point.", [a, 999]), ("military", "Gamma point.", [gone]), ("removed_category", "Beta point.", [b]))
    r = make()["report"]
    text = ai.asked[0][1]
    assert "Alpha point." in text and "Gamma" not in text and "999" not in text and "Global Times reported: Delta drill" in text
    assert [(x["category"], x["date"], x["story_ids"]) for x in r["developments"]] == [
        ("military", str(START), [a]), ("military", str(START), [b]), ("technological", str(SUNDAY), [c])]
    assert r["brief"] and r["connections"] == []


def test_invented_stories_are_dropped(ai):
    a = story("Alpha")
    ai.replies = [{"developments": [{"text": "Made up.", "story_ids": [999]}, {"text": "No source.", "story_ids": []}, {"text": "", "story_ids": [a]},
                                    {"text": "Real, see https://x.com/a (story 3).", "story_ids": [a, 999, a, True]}]}]
    assert make()["report"]["developments"] == [{"category": "military", "date": str(START), "text": "Real, see.", "story_ids": [a]}]


def test_only_real_connections_stay(ai):
    a, b, c = story("Alpha"), story("Beta"), story("Alpha again")
    points(START, ("military", "Alpha.", [a, c]), ("military", "Beta.", [b]))
    good = {"text": "Both name the Shandong.", "shared_fact": "the carrier Shandong", "label": "possible", "story_ids": [a, b]}
    ai.connections = [{**good, "story_ids": [a, a]}, {**good, "story_ids": [a, 999]}, {**good, "story_ids": [a, c]},  # one story, invented, one event
                      {**good, "shared_fact": " "}, {**good, "label": "certain"}, good, {**good, "story_ids": [b, a]}]
    assert make()["report"]["connections"] == [good]


def test_a_full_week_stays_within_its_share(ai):
    for d in range(7):
        day = START + dt.timedelta(days=d)
        points(day, *[(list(config.CATEGORIES)[n % 8], f"Point {d}-{n}. " + "The destroyer sailed past the island. " * 9, [story(f"S{d}-{n}", day)]) for n in range(30)])
    r = make()
    assert r["state"] == "done" and [k for k, _ in ai.asked] == ["developments"] * 3 + ["brief", "connections"]
    seen = "".join(t for _, t in ai.asked)
    assert all(f"Point {d}-0." in seen for d in range(7))  # the best of every day


def test_no_stories_no_request(site, ai):
    assert make()["state"] == "done" and not ai.asked and row()["pdf"] is None
    page = site.get("/weekly").text
    assert "No stories were saved in this week" in page and ">Download PDF<" not in page


def test_limits_then_resume(site, ai):
    story("Alpha"), story("Beta")
    assert weekly.request(START, SUNDAY)
    weekly.step()
    weekly.step()  # the developments are in
    for _ in range(5):  # waiting is not a failure
        ai.replies = [groq.stop("daily", "HTTP 429 raw text", 900)]
        with pytest.raises(groq.Unavailable):
            weekly.step()
    assert row()["state"] == "waiting"
    page = site.get("/weekly").text
    assert "waiting for Groq&#39;s daily limit. Contact Ujjwal &lt;3" in page and "429" not in page
    db.q("UPDATE weekly SET state = 'writing'")  # as a restart would leave it
    assert work()["state"] == "done" and [k for k, _ in ai.asked].count("developments") == 1


@needs_font
def test_failure_keeps_the_old_pdf(site, ai):
    story("Alpha")
    ai.replies = [groq.BadReply("raw text")] * 2  # two bad answers are allowed
    old = make()
    assert old["state"] == "done" and old["attempts"] == 0
    n = len(ai.asked)
    ai.replies = [groq.BadReply("raw text")] * 3
    r = make()
    assert r["state"] == "failed" and r["pdf"] == old["pdf"] and r["report"] == old["report"] and len(ai.asked) == n + 3
    page = site.get("/weekly").text
    assert "could not be made" in page and "Contact Ujjwal &lt;3" in page and "raw text" not in page and "The earlier PDF is still here" in page
    assert site.get(f"/weekly/{START}.pdf").content == bytes(old["pdf"])
    assert not weekly.step()


def test_a_broken_pdf_does_not_block_the_worker(ai, monkeypatch):
    story("Alpha")
    monkeypatch.setattr(export, "available", lambda: True)
    monkeypatch.setattr(export, "weekly_pdf", lambda *a: 1 / 0)
    assert make()["state"] == "failed"


def test_page_and_double_click(site, ai):
    story("Alpha")
    page = site.get("/weekly").text
    assert 'aria-current="page">Weekly' in page and "Last week: from 14 December 2026 to 20 December 2026" in page
    assert "This week so far: from 21 December 2026 to 21 December 2026" in page and "No report has been made yet" in page
    csrf = page.split('name="csrf" value="')[1].split('"')[0]
    for said in ("Started: from 14 December 2026 to 20 December 2026.", "already being made"):
        assert said in site.post("/weekly", data={"csrf": csrf, "week": str(START)}).text.replace("&#39;", "'")
    assert db.one("SELECT count(*) AS n FROM weekly")["n"] == 1 and "Waiting to start" in site.get("/weekly").text
    work()
    page = site.get("/weekly").text
    assert "Ready." in page and "The navy sailed east of Taiwan." in page and "e.cn" not in page
    assert site.post("/weekly", data={"week": str(START)}).status_code == 403


def test_without_a_key(site, ai, monkeypatch):
    story("Alpha")
    had_pdf = make()["pdf"] is not None
    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    page = site.get("/weekly").text
    assert "GROQ_API_KEY" in page and (">Download PDF<" in page) == had_pdf
    csrf = page.split('name="csrf" value="')[1].split('"')[0]
    assert "Nothing was started" in site.post("/weekly", data={"csrf": csrf}).text and row()["state"] == "done"


def test_sign_in_is_needed(site):
    story("Alpha")
    make()
    with TestClient(web.app) as c:
        for r in (c.get("/weekly", follow_redirects=False), c.get(f"/weekly/{START}.pdf", follow_redirects=False), c.post("/weekly", follow_redirects=False)):
            assert r.status_code == 303 and r.headers["location"] == "/login"
    for bad in ("2026-12-07", "x", "2026-99-99"):
        assert site.get(f"/weekly/{bad}.pdf").status_code == 404


@needs_font
def test_pdf_holds_only_the_summary(site, ai):
    a = story("Alpha", outlet="scmp.com", source="GDELT news index", link="https://www.scmp.com/a?x=1")
    story("Alpha", sid=a, source="Ministry of National Defense (English)", link="http://eng.mod.gov.cn/1")
    b = story("Beta", SUNDAY, "technological", link="javascript:alert(1)")
    story("Beta", sid=b, link="https://www.globaltimes.cn/b")
    points(START, ("military", "The ministry (scmp.com) said 山东舰 sailed 🚢. See https://a.cn/x", [a]))
    points(SUNDAY, ("technological", "The carrier trained.", [b]))
    make()
    r = site.get(f"/weekly/{START}.pdf")
    assert r.headers["content-type"] == "application/pdf" and 'filename="chinalens-weekly-2026-12-14-to-2026-12-20.pdf"' in r.headers["content-disposition"]
    words, links = read(r.content)
    assert words.startswith("Weekly summary: from 14 December 2026 to 20 December 2026 TL;DR The navy sailed east of Taiwan.")
    for w in ("Military", "Technological", "14 December 2026", "Ministry of National Defense, South China Morning Post", "山东舰", "Global Times", "page 1"):
        assert w in words, w
    for w in ("http", "www", ".com", "javascript", "Taiwan Strait", "Possible connections", "Exported", "AI", "stories", "Other developments"):
        assert w not in words, w
    assert {"http://eng.mod.gov.cn/1", "https://www.scmp.com/a?x=1", "https://www.globaltimes.cn/b"} == set(links)
    ai.connections = [{"text": "Both name the Shandong.", "shared_fact": "the carrier Shandong", "label": "well supported", "story_ids": [a, b]}]
    make()
    words, more = read(row()["pdf"])
    assert "Possible connections Well supported 1. Both name the Shandong." in words and "1. The ministry" in words and "2. The carrier trained." in words and "Shared fact: the carrier Shandong" in words and len(more) > len(links)


@pytest.mark.skipif(not export.available(), reason="the font is not in models/ (run models/get.py)")
def test_a_saved_report_gets_the_new_layout_without_groq(site, ai):
    a = story("Alpha")
    points(START, ("military", "The navy sailed.", [a]))
    make()
    asked, finished = len(ai.asked), row()["finished_at"]
    db.q("UPDATE weekly SET pdf = 'old', pdf_layout = 1")
    weekly.step()
    assert "1. The navy sailed." in read(row()["pdf"])[0] and len(ai.asked) == asked and row()["finished_at"] == finished
    db.q("UPDATE weekly SET pdf = 'kept', pdf_layout = 1, report = report - 'developments'")  # cannot be made: the old file stays
    weekly.step()
    assert bytes(row()["pdf"]) == b"kept" and row()["pdf_layout"] == weekly.LAYOUT


def test_outlet_names():
    for given, name in (("scmp.com", "South China Morning Post"), ("www.taipeitimes.com", "Taipei Times"), ("some-paper.co.uk", "Some Paper"), ("mnd.gov.tw", "MND"),
                        ("South China Morning Post: China's military", "South China Morning Post"), ("PLA Daily (RSSHub)", "PLA Daily"), ("U.S. Navy", "U.S. Navy")):
        assert weekly.outlet(given) == name
    assert weekly.tidy("The U.S. sent 1.5 tonnes, wrote scmp.com.") == "The U.S. sent 1.5 tonnes, wrote South China Morning Post."


@pytest.mark.skipif(not export.available(), reason="the font is not in models/ (run models/get.py)")
def test_source_names_are_not_split_at_the_end_of_a_line():
    from pypdf import PdfReader
    day = dt.date(2026, 12, 14)
    for n in range(240):  # the names start at every place on the line
        entry = {"date": day, "text": "a " * (60 + n // 6) + "i" * (n % 6) + " end.", "sources": [("Globaltimes", "https://e.cn/1"), ("Chinadaily", "https://e.cn/2")]}
        text = PdfReader(io.BytesIO(export.weekly_pdf(day, day, "", [("PLA", [entry])], []))).pages[0].extract_text()
        assert "Globaltimes" in text and "Chinadaily" in text, n


def test_curly_quotes_become_plain():
    from app import summary
    for tidy in (weekly.tidy, summary.tidy):
        assert tidy("Taiwan\u2019s \u201cJ\u201115\u201d jets") == "Taiwan's \"J-15\" jets"
