import csv
import datetime as dt
import io
import json
import os
import types

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://osint@localhost:5544/osint_test")
os.environ.update(DASHBOARD_USERNAME="tester", DASHBOARD_PASSWORD="test-password-1", SECRET_KEY="x" * 40, COOKIE_SECURE="false", REQUEST_DELAY="0", ANTHROPIC_API_KEY="")

from fastapi.testclient import TestClient  # noqa: E402

from app import collect, config, db, export, extract, fetch, gdelt, match, model, rsshub, sitecheck, translate, web  # noqa: E402
from app.fetch import Page  # noqa: E402

TODAY = dt.date.today()
D = TODAY.strftime("%Y%m/%d")
LONG = ("The Eastern Theater Command said its naval forces held a live-fire exercise in the Taiwan Strait on Monday. "
        "Officers described joint operations between destroyers, frigates and aircraft over several hours of training. "
        "A spokesperson said the troops tested blockade procedures, air defence, anti-submarine work and resupply at sea. "
        "Observers noted that the drill followed a visit by foreign officials and was longer than previous patrols. ")


@pytest.fixture(scope="session", autouse=True)
def close_pool():
    yield
    db.pool.close()


@pytest.fixture()
def fresh(monkeypatch):
    monkeypatch.setattr(gdelt, "links", lambda m, c: ([], "20261222000000"))  # no downloads in tests
    if db.pool.closed:
        # A closed pool cannot be opened again, so every test starts with a working one
        db.pool = type(db.pool)(config.DATABASE_URL, min_size=1, max_size=8, open=False, kwargs=db.pool.kwargs)
        db.pool.open(wait=True)
    monkeypatch.setattr(db.pool, "close", lambda *_: None)  # the dashboard closes it, and it cannot be opened again
    db.q("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    db.init()
    yield


def html(title, body, url="https://news.example.com/a"):
    paras = "".join(f"<p>{s}.</p>" for s in body.split(". ") if s.strip())
    return Page(url, 200, f"<html><head><title>{title}</title></head><body><article><h1>{title}</h1>{paras}</article></body></html>".encode(), "text/html; charset=utf-8")


class FakeFetcher:
    pages, robots_text = {}, ""

    def get(self, url, browser=False):
        if browser:
            raise fetch.FetchError("no browser")
        if url not in self.pages:
            raise fetch.FetchError("HTTP 404")
        return self.pages[url]

    def robots(self, url):
        return {"text": self.robots_text}

    def close(self):
        pass


def test_seed_keywords():
    rows = list(csv.DictReader(open(db.ROOT / "seed/keywords.csv", encoding="utf-8")))
    on = [r for r in rows if r["enabled"] == "true"]
    assert len(on) >= 600  # the owner set no upper limit
    assert sum(r["origin"] == "your list" for r in on) == 500
    assert len({r["english"].lower() for r in rows}) == len(rows) == len({r["chinese"] for r in rows})
    assert {r["category"] for r in rows} == set(config.KEYWORD_CATEGORIES)
    assert {r["weight"] for r in rows if r["category"] == "general"} == {"0"}


def test_matching(fresh):
    m = match.load_matcher()
    names = lambda ids: {m.kw[i]["en"] for i in ids}
    ids, strong = m.match("PLA holds drill", LONG, "en")
    assert strong and "PLA" in names(ids) and m.category(ids, "Live-fire exercise near Taiwan")
    assert not m.match("Pig hogs attention at wedding", "Children in Beijing, China, carried exports and imports.", "en")[1]
    assert not m.match("A plan", "We plan a place to play", "en")[1]          # PLA is not matched inside words
    ids, strong = m.match("西部战区组织实弹演习", "西部战区陆军某合成旅近日展开训练", "zh")
    assert strong and "Western Theater Command" in names(ids)


def test_duplicates(fresh):
    s = db.one("SELECT * FROM sources LIMIT 1")
    r = collect.Run()

    def add(n, title, body):
        r.save(s, {"key": f"https://e.com/{n}"}, {"title": title, "body": body, "date": TODAY})
        return db.one("SELECT story_id FROM articles WHERE url = %s", (f"https://e.com/{n}",))["story_id"]
    a = add(1, "Drill", LONG * 2)
    assert add(2, "Same text, other headline", LONG * 2) == a
    assert add(3, "Lightly edited", "BEIJING, Dec. 22 (Xinhua) -- " + (LONG * 2)[:-60]) == a
    assert add(4, "Other", "Farmers in Hunan harvested rice under clear skies while traders watched prices. " * 8) != a
    # Two daily bulletins with the same wording and different figures stay separate
    b = LONG + "It detected {} aircraft, {} vessels and {} balloons, of which {} crossed the median line."
    assert add(5, "Bulletin 1", b.format(45, 11, 2, 31)) != add(6, "Bulletin 2", b.format(12, 7, 0, 9))
    r2 = collect.Run()  # signatures survive a restart
    assert r2.dups.find("none", match.signature(LONG * 2 + "End.", "en"), []) == a


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "http://10.0.0.5/", "http://169.254.169.254/x", "http://[::1]/", "http://db/", "https://example.com:5432/"])
def test_private_addresses_refused(url):
    with pytest.raises(fetch.FetchError):
        fetch.assert_public(url)


def test_url_cleaning():
    assert fetch.dedupe_key("HTTP://News.Example.com/a/1.html?utm_source=x&id=3#top") == "https://news.example.com/a/1.html?id=3"
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "ftp://a.com/x"):
        with pytest.raises(fetch.FetchError):
            fetch.clean_url(bad)


def test_extract_gb2312():
    p = Page("http://x.cn/", 200, '<html><head><meta charset="gb2312"></head><body><a href="./202612/t20261221_1.html">东部战区演习</a></body></html>'.encode("gb18030"), "text/html")
    assert extract.page_links(p)[0]["title"] == "东部战区演习"
    assert extract.page_links(p)[0]["date"] == dt.date(2026, 12, 21)


def site(n=6, body=LONG):
    base = "https://news.example.com"
    links = [f"{base}/{D}/{100000 + i}.html" for i in range(n)]
    pages = {base + "/": Page(base + "/", 200, ("<html><body>" + "".join(f'<a href="{u}">Headline number {i}</a>' for i, u in enumerate(links)) + "</body></html>").encode(), "text/html")}
    for i, u in enumerate(links):
        pages[u] = html(f"Navy drill report {i}", body + f"Report {i} covers {['east', 'west', 'north', 'south', 'middle', 'outer'][i % 6]} waters. " * 4, u)
    return base + "/", pages


def test_site_check(fresh):
    url, pages = site()
    f = FakeFetcher()
    f.pages = pages
    src = db.one("INSERT INTO sources (name, url, kind) VALUES ('T', %s, 'press') RETURNING *", (url,))
    r = sitecheck.check(src, f)
    assert r["check_status"] == "ready" and r["method"] == "page" and len(r["check_report"]["samples"]) == 3
    f.robots_text = "User-agent: ClaudeBot\nDisallow: /\n"
    r = sitecheck.check(src, f)
    assert r["check_status"] == "ready" and r["headline_only"]
    f.pages, f.robots_text = {}, ""
    assert sitecheck.check(src, f)["check_status"] == "blocked"


def test_ai_objection_ignores_other_bots():
    assert not sitecheck.ai_objection("User-agent: BadBot\nDisallow: /\n\nUser-agent: *\nDisallow: /search\n")
    assert sitecheck.ai_objection("User-agent: GPTBot\nUser-agent: Other\nDisallow: /")


def test_run_and_ai_step(fresh, monkeypatch):
    url, pages = site()
    f = FakeFetcher()
    f.pages = pages
    monkeypatch.setattr(collect, "Fetcher", lambda: f)
    db.q("INSERT INTO sources (name, url, kind, method, active) VALUES ('T', %s, 'press', 'page', true)", (url,))
    for _ in range(2):  # the second run must add nothing
        collect.run(db.one("INSERT INTO runs (trigger) VALUES ('manual') RETURNING id")["id"])
    assert db.one("SELECT count(*) AS n FROM articles")["n"] == 6
    assert db.one("SELECT stats FROM runs ORDER BY id DESC LIMIT 1")["stats"]["T"]["new"] == 0
    stories = db.q("SELECT * FROM stories WHERE status = 'pending' ORDER BY id")
    assert stories
    answer = {"relevant": True, "reason": "r", "category": "technological", "tags": ["internal-security", "technological"], "title_en": "T", "summary_en": "S"}

    def result(i, ok=True):
        msg = types.SimpleNamespace(stop_reason="end_turn" if ok else "refusal", content=[types.SimpleNamespace(type="text", text=json.dumps(answer))])
        return types.SimpleNamespace(custom_id=f"story-{i}", result=types.SimpleNamespace(type="succeeded", message=msg))

    class Api:
        sent, ok = [], True

        def __init__(self):
            self.messages = types.SimpleNamespace(batches=self)

        def create(self, requests):
            Api.sent = [int(r["custom_id"][6:]) for r in requests]
            Api.n = getattr(Api, "n", 0) + 1
            return types.SimpleNamespace(id=f"b{Api.n}")

        def retrieve(self, _):
            return types.SimpleNamespace(processing_status="ended")

        def results(self, _):
            return [result(i, Api.ok) for i in Api.sent]
    monkeypatch.setattr(model, "enabled", lambda: True)
    monkeypatch.setattr(model, "client", Api)
    Api.ok = False
    for _ in range(6):  # three failures send a story to review instead of losing it
        model.step()
    assert db.one("SELECT status FROM stories WHERE id = %s", (stories[0]["id"],))["status"] == "needs_review"
    db.q("UPDATE stories SET status = 'pending', attempts = 0 WHERE status = 'needs_review'")
    Api.ok = True
    model.step(), model.step()
    s = db.one("SELECT * FROM stories WHERE id = %s", (stories[0]["id"],))
    assert (s["status"], s["category"], s["tags"]) == ("relevant", "technological", ["internal-security"])


def test_stricter_matching(fresh):
    m = match.load_matcher()
    ok = lambda title, body="", lang="zh": m.match(title, body, lang)[1]
    assert ok("辽宁舰编队在南海开展实战化训练")
    assert not ok("海南海洋欢乐世界联合鸿洲游艇会开展水母领养公益行动")
    assert not ok("日本昭和南海地震80周年 中国专家谈防灾")
    assert not ok("粤港澳大湾区社会工作交流活动在广州南沙举办 中国多地代表参加")
    assert not ok("俄称打击乌军多处目标", "俄罗斯国防部21日发布通报说，命中多处导弹阵地，防空部队击落101架无人机。")
    assert not ok("美国国防部宣布向以色列出售战斗机和防空导弹")
    assert not ok("Iran launches ballistic missile in live-fire exercise", "TEHRAN, Dec. 21 (Xinhua) -- Iran fired a ballistic missile.", "en")
    assert ok("PLA Navy holds live-fire exercise", "", "en")
    # one strong term far down a long article is a passing mention
    assert not ok("China's rice harvest sets record", "Farmers in Hunan were glad. " * 60 + "A ballistic missile film was shown.", "en")
    assert not ok("HOW RETAILERS CAN HELP EVERY SHOPPER GET PLAN B FAST", "", "en")
    assert ok("CHINA AIRCRAFT CARRIER RETURNS AFTER LIVE-FIRE EXERCISE", "", "en")
    assert match.clean_title("辽宁舰编队创造长周期海上部署纪录 - 中国军网") == "辽宁舰编队创造长周期海上部署纪录"


def test_similar_headlines(fresh):
    d = match.Duplicates()
    d.add_title(1, "China's aircraft carrier group conducts two-month training in distant waters", TODAY)
    d.add_title(2, "PLA Navy holds live-fire drill in East China Sea", TODAY)
    d.add_title(3, "辽宁舰编队创造长周期海上部署纪录", TODAY)
    d.add_title(4, "Taiwan reports 45 PLA aircraft near the island", TODAY)
    assert d.same_event("Update: China's aircraft carrier group conducts two-month training in distant waters", TODAY - dt.timedelta(days=1)) == 1
    assert d.same_event("China's aircraft carrier group conducts two-month training in distant waters", TODAY - dt.timedelta(days=5)) is None
    assert d.same_event("PLA Navy holds live-fire drill in South China Sea", TODAY) is None
    assert d.same_event("辽宁舰编队创造长周期海上部署纪录_军事频道_中华网", TODAY) == 3
    assert d.same_event("Taiwan reports 12 PLA aircraft near the island", TODAY) is None


def test_gdelt_source(fresh, monkeypatch):
    now = dt.datetime(2026, 12, 22, 10, 50)
    assert gdelt.stamps(None, now)[-1] == "20261222103000" and len(gdelt.stamps(None, now)) == 96
    assert gdelt.stamps("20261222100000", now) == ["20261222101500", "20261222103000"]
    assert gdelt.stamps("20261222103000", now) == [] and len(gdelt.stamps("20260101000000", now)) <= 72 * 4 + 1
    item = lambda host, n, title, matched: {"url": f"http://{host}/{n}", "key": f"https://{host}/{n}", "host": host, "title": title, "date": TODAY, "matched": matched}
    found = [item("www.81.cn", 1, "北部战区海军某大队组织实弹演习", True), item("news.example.com", 2, "PLA Navy holds live-fire exercise", True),
             item("mil.gmw.cn", 3, "今日天气", False)]
    monkeypatch.setattr(gdelt, "links", lambda m, c: ([dict(i) for i in found], "20261222103000"))
    monkeypatch.setattr(collect, "Fetcher", FakeFetcher)  # every page fails to open
    for _ in range(2):
        collect.run(db.one("INSERT INTO runs (trigger) VALUES ('manual') RETURNING id")["id"])
    rows = {r["url"]: r for r in db.q("SELECT a.*, s.kind FROM articles a JOIN sources s ON s.id = a.source_id")}
    assert set(rows) == {"https://www.81.cn/1", "https://news.example.com/2"}  # headline and link kept, once
    assert rows["https://www.81.cn/1"]["outlet"] is None and rows["https://www.81.cn/1"]["kind"] == "prc_government"
    assert rows["https://news.example.com/2"]["outlet"] == "news.example.com"
    assert db.one("SELECT cursor FROM sources WHERE method = 'gdelt'")["cursor"] == "20261222103000"


def test_rsshub_source(fresh, monkeypatch):
    assert rsshub.address("rsshub://huanqiu/news/mil") == rsshub.address("https://rsshub.app/huanqiu/news/mil") == "rsshub:/huanqiu/news/mil"
    assert rsshub.address("https://example.com/x") is None and rsshub.address("rsshub:/../x") is None and rsshub.address("rsshub:/a?b=http://x") is None
    text = "东部战区海军某支队近日组织多艘舰艇赴某海域开展实弹射击训练。" * 6
    feed = f"""<rss version="2.0"><channel><title>t</title>
      <item><title>东部战区海军组织实弹演习</title><link>http://www.example.cn/{D}/1.html</link><description><![CDATA[<p>{text}</p>]]></description></item>
      <item><title>不允许采集的页面标题</title><link>http://www.example.cn/private/2.html</link></item></channel></rss>""".encode()
    monkeypatch.setattr(rsshub, "_get", lambda route: feed)
    f = FakeFetcher()
    from protego import Protego
    f.robots = lambda url: {"text": "", "parser": Protego.parse("User-agent: *\nDisallow: /private/")}
    src = db.one("INSERT INTO sources (name, url, kind, lang) VALUES ('R', 'rsshub:/x/y', 'state_media', 'zh') RETURNING *")
    r = sitecheck.rsshub.check(src, f)
    assert r["check_status"] == "ready" and "1 articles, 1 of them with text" in r["check_report"]["summary"]
    monkeypatch.setattr(collect, "Fetcher", lambda: f)
    db.q("UPDATE sources SET method = 'feed', active = true WHERE id = %s", (src["id"],))
    collect.run(db.one("INSERT INTO runs (trigger) VALUES ('manual') RETURNING id")["id"])
    a = db.one("SELECT * FROM articles")
    assert a["body"].startswith("东部战区海军某支队") and a["published_on"] == TODAY


def test_passing_site_starts_by_itself(fresh, monkeypatch):
    url, pages = site()
    f = FakeFetcher()
    f.pages = pages
    monkeypatch.setattr(sitecheck, "Fetcher", lambda: f)
    sid = db.one("INSERT INTO sources (name, url, kind) VALUES ('T', %s, 'press') RETURNING id", (url,))["id"]
    sitecheck.run_check(sid)
    assert db.one("SELECT active FROM sources WHERE id = %s", (sid,))["active"]
    db.q("UPDATE sources SET active = false, paused = true WHERE id = %s", (sid,))
    sitecheck.run_check(sid)
    db.init()
    assert not db.one("SELECT active FROM sources WHERE id = %s", (sid,))["active"]


def test_web(fresh):
    with TestClient(web.app) as c:
        assert c.get("/", follow_redirects=False).headers["location"] == "/login"
        assert c.post("/runs", follow_redirects=False).headers["location"] == "/login"
        assert c.post("/login", data={"username": "tester", "password": "nope"}).status_code == 401
        assert c.post("/login", data={"username": "tester", "password": "test-password-1"}).status_code == 200
        assert c.post("/runs", data={"csrf": "bad"}).status_code == 403
        import re
        token = re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)
        s = db.one("SELECT * FROM sources WHERE check_status = 'unchecked' LIMIT 1")
        st = db.one("INSERT INTO stories (status, category, title_en) VALUES ('relevant', 'military', '<script>x</script>') RETURNING id")["id"]
        db.q("""INSERT INTO articles (story_id, source_id, url, title, lang, text_hash) VALUES (%s, %s, 'https://a.com/1', 't', 'en', 'h')""", (st, s["id"]))
        for u in ("/", "/?day=all&text=100%25&kind=press", "/?view=rejected", f"/story/{st}", "/sources", f"/sources/{s['id']}", "/keywords", "/keywords?edit=1", "/keywords.csv", "/runs", "/?category=military", "/?day=junk"):
            r = c.get(u)
            assert r.status_code == 200, u
            assert "<script>x" not in r.text
        assert "already in the list" in c.post("/keywords", data={"csrf": token, "en": "pla", "category": "military"}).text
        assert "1 keywords added or updated, 1 rows skipped" in c.post("/keywords-import", data={"csrf": token}, files={"file": ("k.csv", "english,chinese,category,weight\nnew term,新词,military,2\nbad,x,nope,2\n")}).text
        r = c.post("/sources", data={"csrf": token, "url": "example.com/mil", "kind": "press"})
        assert "Checking the site" in r.text
        assert "not a web address" in c.post("/sources", data={"csrf": token, "url": "javascript:alert(1)"}).text
        assert c.post(f"/sources/{s['id']}", data={"csrf": token, "action": "start"}).status_code == 400  # not yet checked
        assert "Started" in c.post("/runs", data={"csrf": token}).text
        assert "Paused" in c.post(f"/sources/{s['id']}", data={"csrf": token, "action": "pause"}).text
        c.post("/keywords", data={"csrf": token, "en": "sea test", "zh": "海试", "category": "internal-security", "ignore": "上海试点"})
        assert db.one("SELECT ignore FROM keywords WHERE en = 'sea test'")["ignore"] == "上海试点"


class FakeTranslator:
    def text(self, text):
        return "\n".join("EN<" + p[:4] + ">" for p in text.split("\n") if p.strip())

    def texts(self, texts):
        return [self.text(t) for t in texts]


def test_translation_pieces():
    assert translate.pieces("海军演习。“可以起飞！”他说；结束") == ["海军演习。", "“可以起飞！”", "他说；", "结束"]
    long = "，".join(["海军舰艇编队开展训练"] * 40) + "。"
    cut = translate.pieces(long)
    assert "".join(cut) == long and max(map(len, cut)) <= translate.MAX_PIECE
    assert "".join(translate.pieces("军" * 500)) == "军" * 500


def test_translation_terms():
    assert "J-20" in translate.prepare("歼-20首飞") and "DF-26" in translate.prepare("东风26导弹")
    assert translate.prepare("一场报告--军事-") == "一场报告"
    assert translate.polish("北部战区海军训练", "The Party ' s navy in the northern war zone") == "The Party's navy in the Northern Theater Command"
    assert translate.polish("战争", "a northern war zone") == "a northern war zone"


def test_translation_step_and_label(fresh, monkeypatch):
    monkeypatch.setattr(translate, "translator", FakeTranslator)
    s = db.one("SELECT * FROM sources WHERE lang = 'zh' LIMIT 1")
    r = collect.Run()
    zh = "东部战区海军在台湾海峡组织实弹演习，<b>多艘驱逐舰</b>参加训练。\n" * 6
    r.save(s, {"key": "https://e.cn/1"}, {"title": "东部战区组织实弹演习", "body": zh, "date": TODAY})
    r.save(s, {"key": "https://e.cn/2"}, {"title": "农民收获水稻", "body": "天气晴朗，粮食丰收。" * 10, "date": TODAY})
    r.save(s, {"key": "https://e.cn/3"}, {"title": "PLA holds live-fire drill near Taiwan", "body": LONG, "date": TODAY})
    model.step()
    while translate.step():
        pass
    rows = {a["url"][-1]: a for a in db.q("SELECT * FROM articles")}
    assert rows["1"]["title_en"] == "EN<东部战区>" and rows["1"]["body_en"] and rows["1"]["translated_by"] == translate.NAME
    assert rows["1"]["title"] == "东部战区组织实弹演习" and rows["1"]["body"] == zh  # the original is kept
    assert rows["2"]["title_en"] is None                                          # not shown, so not translated
    assert rows["3"]["title_en"] is None and rows["3"]["body_en"] is None         # already English
    with TestClient(web.app) as c:
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        page = c.get("/?day=all").text
        assert page.count("Machine translated") == 1 and "东部战区组织实弹演习" in page and "EN&lt;东部战区&gt;" in page
        story = c.get(f"/story/{rows['1']['story_id']}").text
        assert "Machine translated" in story and "Original text" in story and "without human review" in story
        assert "Machine translated" not in c.get(f"/story/{rows['3']['story_id']}").text


def test_translation_failure_is_not_repeated_for_ever(fresh, monkeypatch):
    class Broken:
        def texts(self, texts):
            raise RuntimeError("broken")
    monkeypatch.setattr(translate, "translator", Broken)
    s = db.one("SELECT * FROM sources WHERE lang = 'zh' LIMIT 1")
    collect.Run().save(s, {"key": "https://e.cn/1"}, {"title": "东部战区组织实弹演习", "body": "", "date": TODAY})
    for _ in range(3):
        with pytest.raises(RuntimeError):
            translate.step()
    assert not translate.step()


def test_source_samples_translated(fresh, monkeypatch):
    monkeypatch.setattr(translate, "translator", FakeTranslator)
    sid = db.one("SELECT id FROM sources WHERE lang = 'zh' LIMIT 1")["id"]
    db.q("UPDATE sources SET check_status = 'ready', check_report = %s WHERE id = %s",
         (json.dumps({"summary": "ok", "samples": [{"title": "海军演习开始", "url": "https://e.cn/1", "ok": True, "excerpt": "训练"}]}), sid))
    assert translate.step() and not translate.step()
    with TestClient(web.app) as c:
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        page = c.get(f"/sources/{sid}").text
    assert "Machine translated" in page and "EN&lt;海军演习&gt;" in page and "海军演习开始" in page


@pytest.mark.skipif(not translate.available(), reason="the translation model is not in models/ (run models/get.py)")
def test_real_translation():
    out = translate.Translator().text("中国海军在南海举行军事演习。\nPLA 2026")
    assert "South China Sea" in out and out.endswith("\nPLA 2026") and not translate.HAN.search(out)


def pdf_of(response):
    from pypdf import PdfReader
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    r = PdfReader(io.BytesIO(response.content))
    links = {a.get_object()["/A"]["/URI"] for p in r.pages for a in p.get("/Annots", []) if "/A" in a.get_object()}
    return "\n".join(p.extract_text() for p in r.pages), links


@pytest.fixture()
def exported(fresh, monkeypatch):
    monkeypatch.setattr(translate, "translator", FakeTranslator)
    s = db.one("SELECT * FROM sources WHERE lang = 'zh' LIMIT 1")
    r = collect.Run()
    zh = "东部战区海军在台湾海峡组织实弹演习，多艘驱逐舰参加训练。\n" * 6
    r.save(s, {"key": "https://e.cn/1", "url": "http://e.cn/1"}, {"title": "东部战区组织实弹演习", "body": zh, "date": TODAY})
    r.save(s, {"key": "https://e.cn/2"}, {"title": "=1+1 PLA holds live-fire drill near Taiwan 😀 Erdoğan", "body": LONG, "date": TODAY})
    model.step()
    while translate.step():
        pass
    with TestClient(web.app) as c:
        yield c


def test_export_needs_sign_in(exported):
    for path in ("/export.pdf", "/export.xlsx", "/story/1/export.pdf"):
        r = exported.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"


def test_export_excel(exported):
    from openpyxl import load_workbook
    exported.post("/login", data={"username": "tester", "password": "test-password-1"})

    def rows(query=""):
        return list(load_workbook(io.BytesIO(exported.get("/export.xlsx" + query).content)).active.iter_rows())
    all_rows = rows()
    assert [c.value for c in all_rows[0]] == ["Headline", "Link"] and len(all_rows) == 3 and {len(r) for r in all_rows} == {2}
    found = {r[0].value: r[1] for r in all_rows[1:]}
    link = found["EN<东部战区>"]
    assert link.value == "http://e.cn/1" and link.hyperlink.target == "http://e.cn/1"  # the address as found, not forced to https
    formula = next(r[0] for r in all_rows[1:] if r[0].value.startswith("=1+1"))
    assert formula.data_type == "s"
    assert len(rows("?text=Erdo")) == 2 and len(rows("?text=nothing")) == 1
    assert exported.get("/export.exe").status_code == 404


@pytest.mark.skipif(not export.available(), reason="the font is not in models/ (run models/get.py)")
def test_export_pdf(exported):
    exported.post("/login", data={"username": "tester", "password": "test-password-1"})
    page = exported.get("/").text
    assert "Export all as PDF" in page and 'href="http://e.cn/1"' in page
    text, links = pdf_of(exported.get("/export.pdf"))
    assert "Machine translated" in text and "东部战区组织实弹演习" in text and "http://e.cn/1" in text
    assert {"http://e.cn/1", "https://e.cn/2"} <= links
    assert "Erdoğan" in text or "Erdogan" in text
    # Each section's file holds that section's stories
    sections = {s["category"] for s in db.q("SELECT category FROM stories WHERE status = 'relevant'")}
    for k in sections:
        n = db.one("SELECT count(*) AS n FROM stories WHERE category = %s", (k,))["n"]
        assert f"section={k}" in page and f"{n} stor" in pdf_of(exported.get(f"/export.pdf?section={k}"))[0]
    ids = {a["url"][-1]: a["story_id"] for a in db.q("SELECT url, story_id FROM articles")}
    text, links = pdf_of(exported.get(f"/story/{ids['1']}/export.pdf"))
    assert "without human review" in text and "Original text (Chinese)" in text and "多艘驱逐舰参加训练" in text and "http://e.cn/1" in links
    assert text.index("English text") < text.index("Original text")
    text, _ = pdf_of(exported.get(f"/story/{ids['2']}/export.pdf"))
    assert "Machine translated" not in text and "blockade procedures" in text
    assert exported.get("/story/999/export.pdf").status_code == 404


def test_menu_pages_are_junk(fresh):
    menu = "PDF版下载\n上一版 下一版\n解放军报客户端\n往期回顾 上一期 下一期\n您的IE浏览器版本太低，请升级至IE8及以上版本或安装webkit内核浏览器。"
    assert extract.junk("解放军报", menu) and extract.junk("PLA Daily", "")
    assert not extract.junk("China Military", LONG * 2)                       # a poor headline over a real article
    assert not extract.junk("海军某部开展训练", "海军某部近日开展实弹训练。" * 5)  # a short real article
    s = db.one("SELECT * FROM sources WHERE lang = 'zh' LIMIT 1")
    collect.Run().save(s, {"key": "https://e.cn/9"}, {"title": "解放军报", "body": menu, "date": TODAY})
    db.q("UPDATE stories SET status = 'relevant', category = 'military'")
    db.init()
    assert db.one("SELECT status FROM stories")["status"] == "rejected"
    db.q("UPDATE stories SET status = 'relevant'")  # brought back by the user
    db.init()
    assert db.one("SELECT status FROM stories")["status"] == "relevant"


def test_upgrade_translates_outlet_names_again(fresh):
    assert "PLA Daily" in translate.prepare("解放军报") and "Xinhua" in translate.prepare("新华社北京电")
    s = db.one("SELECT * FROM sources WHERE lang = 'zh' LIMIT 1")
    r = collect.Run()
    for n, title in ((1, "解放军报评论员文章谈强军"), (2, "海军开展实弹演习训练")):
        r.save(s, {"key": f"https://www.mod.gov.cn/{n}"}, {"title": title, "body": "", "date": TODAY})
    db.q("UPDATE articles SET title_en = 'old', translated_by = 'x', link = NULL")
    db.init()
    a, b = db.q("SELECT * FROM articles ORDER BY id")
    assert a["title_en"] is None and b["title_en"] == "old"
    assert a["link"] == "http://www.mod.gov.cn/1" and a["url"] == "https://www.mod.gov.cn/1"


def test_overview_matches_the_lists_it_links_to(exported):
    exported.post("/login", data={"username": "tester", "password": "test-password-1"})
    db.q("UPDATE stories SET first_seen = now() - interval '3 days' WHERE id = (SELECT min(id) FROM stories)")
    newest = web.selection("", "", "", "", "", "relevant")["days"][0]
    o = web.overview("", "", "", "relevant", newest)
    assert len(o["days"]) == 4 and [r["key"] for r in o["rows"]] == list(config.CATEGORIES)
    cells = [(r["key"], c) for r in o["rows"] for c in r["cells"]]
    assert sum(c["n"] for _, c in cells) == 2 and all((c["depth"] > 0) == (c["n"] > 0) and c["depth"] <= 4 for _, c in cells)
    for k, c in cells:
        assert len(web.selection(str(c["day"]), k, "", "", "", "relevant")["stories"]) == c["n"]
    assert web.overview("", "", "no such words", "relevant", newest) == {"days": [], "rows": []}
    page = exported.get("/?category=military&text=drill").text
    assert "2 filters applied" in page and "Clear all" in page and "filters applied" not in exported.get("/").text


def test_story_shows_languages_side_by_side(exported):
    exported.post("/login", data={"username": "tester", "password": "test-password-1"})
    ids = {a["url"][-1]: a["story_id"] for a in db.q("SELECT url, story_id FROM articles")}
    assert 'class="pair"' in exported.get(f"/story/{ids['1']}").text and 'class="pair"' not in exported.get(f"/story/{ids['2']}").text
    db.q("UPDATE articles SET body_en = 'one line only' WHERE story_id = %s", (ids["1"],))  # paragraphs no longer match
    page = exported.get(f"/story/{ids['1']}").text
    assert 'class="pair"' not in page and "one line only" in page and "Original text" in page


def test_pages_load_nothing_from_outside(exported):
    import re
    exported.post("/login", data={"username": "tester", "password": "test-password-1"})
    css = (web.HERE / "static/style.css").read_text(encoding="utf-8")
    for f in re.findall(r"url\(([^)]+)\)", css):
        assert exported.get("/static/" + f).status_code == 200
    r = exported.get("/")
    assert "font-src 'self'" in r.headers["content-security-policy"]
    assert not re.search(r"<script|style=|<link[^>]+https?:", r.text)
