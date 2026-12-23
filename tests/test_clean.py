"""Website text is taken out of articles, and real text stays."""
import pytest
from test_core import LONG as TEXT
from test_core import TODAY, FakeFetcher, close_pool, fresh, html  # noqa: F401  (fixtures)

from app import clean, collect, db

LONG = TEXT.strip()
ZH = "初冬时节，南部战区空军某部组织实战化协同训练，号手们迅速架设装备天线，完成战斗准备。"
MENU = "要闻\n评论\n图片\n视频\n更多\n特战\n女兵\n外军\n维和\n兵器\n空天\n军粮\n文化\n搜索\n显示与隐藏侧边栏\n搜索\n空军\n焦点图\n正文\n"


@pytest.mark.parametrize("title, body, expected", [
    ("协同训练", MENU + "协同训练\n来源：中国军网-解放军报\n责任编辑：杜圣智\n发布：2026-12-23 08:06:05\n手机看\n分享到\n" + ZH, ZH),
    ("Xi signs order", "By continuing to browse our site you agree to our use of cookies, revised Privacy Policy.\nCGTN\n" + LONG, LONG),
    ("救灾", f"救灾\n2026年12月16日10:07 | 来源：解放军报222\n订阅已订阅已收藏收藏小字号\n点击播报本文，约\n{ZH}\n(责编：刘青、唐宋)\n分享让更多人看到\n- 评论\n- 关注\n推荐阅读\n别的新闻\n打开", ZH),
    ('PLA prepares for a Taiwan Hellscape', '|  |  | PLA prepares for a Taiwan "Hellscape" Asia \\|  December 23, 2026 8:11:25 AM IST |  | ' + LONG, LONG),
    ("辽宁舰", f"{ZH}\n更多猛料！欢迎扫描左方二维码关注新浪军事官方微信（sinamilnews）\n热门推荐\n- 【 军事 】 欧洲最大空军演习启动，俄反应强烈，多国战机参加\nCopyright © 1996-2026 SINA Corporation", ZH),
    # photo captions below a list of other stories, and a photo story of one short line
    ("远海训练", f"朋友圈\n推荐阅读\n{'别的新闻说了很多别的事情，' * 4}\n2026-12-01 09:44\n海军辽宁舰编队舰载战斗机着舰。\n新华社发（白杨摄）", "海军辽宁舰编队舰载战斗机着舰。\n新华社发（白杨摄）"),
    ("海上训练", MENU + "冬日，海军某支队组织海上训练。时佳龙摄\n推荐阅读\n打开", "冬日，海军某支队组织海上训练。时佳龙摄"),
])
def test_website_text_is_removed(title, body, expected):
    assert clean.clean(body, title) == expected
    assert clean.clean(expected, title) == expected


def test_real_text_stays():
    poem = "\n".join(["月色温柔", "把甲板擦洗", "夜航的灯火", "点亮潮汐", "跳跃的星光", "碎成涟漪", "迎接金色的晨曦", "守住这一方", "小小的阵地",
                      "家人在身后", "我们向前进", "迎着曙光", "驶向胜利"])
    table = f"{LONG}\nThe order of battle follows below.\nThe figures are for one year.\n| Ship | Type | Year |\n| Liaoning | carrier | 2012 |"
    talks = f"黄土塬上军旗红\n——地震抢险救灾纪实\n■解放军报记者 张磊峰\n{ZH}\n第一，坚持。\n第二，前进。\n（记者张磊峰）"
    share = f"{LONG}\nThe minister said countries must share related news and most read reports in full, and copyright law applies."
    for text in (LONG, poem, table, talks, share):
        assert clean.clean(text, "x") == text
    # words that begin an article are only used above the first real sentence
    assert clean.clean(f"{ZH}\n正文\n{ZH}", "x") == f"{ZH}\n正文\n{ZH}"


def test_link_lists_are_removed():
    body = f"{LONG}\nTen photos of the week\nWhat to watch this winter\nOther big stories\nThe end."
    links = ["Ten photos of the week", " What to watch\nthis winter", "Other big stories"]
    assert clean.clean(body, "x", links) == LONG + "\nThe end."
    assert clean.clean(body, "x", links[:1]) == body  # one linked line can be a source


def test_collected_article_is_clean(fresh, monkeypatch):  # noqa: F811
    url = f"https://news.example.com/{TODAY:%Y%m/%d}/a.html"
    f = FakeFetcher()
    f.pages = {url: html("PLA Navy holds live-fire drill", "By continuing to browse our site you agree to our use of cookies. " + LONG, url)}
    s = db.one("SELECT * FROM sources WHERE lang = 'en' AND NOT headline_only LIMIT 1")
    r, n = collect.Run(), collect.counts()
    r.item(f, s, {"key": url, "url": url, "title": "", "date": TODAY}, n, TODAY)
    r.item(f, s, {"key": url + "2", "url": url + "2", "title": "东部战区海军组织实弹演习", "date": TODAY, "body": MENU * 2}, n, TODAY)
    rows = {a["url"]: a["body"] for a in db.q("SELECT url, body FROM articles")}
    assert rows[url] and "cookies" not in rows[url]
    assert rows[url + "2"] == ""  # only a menu: the headline and link are kept


def test_saved_articles_are_cleaned_once(fresh):  # noqa: F811
    s = db.one("SELECT * FROM sources WHERE lang = 'zh' LIMIT 1")
    r = collect.Run()
    for n, body in enumerate((MENU + "手机看\n" + ZH, ZH)):
        r.save(s, {"key": f"https://e.cn/{n}"}, {"title": f"东部战区演习{n}", "body": body, "date": TODAY})
    db.q("UPDATE articles SET title_en = 'T', body_en = 'B', translated_by = 'M', translate_version = 2")
    db.q("DELETE FROM settings")
    db.init()
    first, second = db.q("SELECT * FROM articles ORDER BY url")
    assert (first["body"], first["title_en"], first["body_en"]) == (ZH, "T", None)  # its text is translated again
    assert (second["body"], second["body_en"]) == (ZH, "B")                          # nothing to clean, nothing to redo
    db.q("UPDATE articles SET body = %s WHERE id = %s", (MENU + "手机看\n" + ZH, first["id"]))
    db.init()  # done already, so it is not repeated at every start
    assert db.one("SELECT body FROM articles WHERE id = %s", (first["id"],))["body"].startswith("要闻")
