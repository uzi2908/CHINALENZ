"""Takes website text out of an article: menus, share buttons, cookie notices and lists of other stories.
It cuts only at known words, and never cuts a real sentence that comes before the article or its first lines."""
import re

VERSION = 1  # raise it to clean the saved articles again at the next start

_HAN = re.compile(r"[\u4e00-\u9fff]")
# Whole lines that are never part of an article
_LINE = re.compile(r"""(?ix)
    by\ continuing\ to\ browse\ our\ site.*|keep\ up\ to\ date\ with\ all\ the\ top\ trends.*|i\ agree|choose\ your\ language|cgtn|china\ news|ask|search|video|news|subscribe
    |share(\ -\ wechat)?|advertisement|disinformation\ report\ hotline.*|京ICP.*|京公网安备.*|互联网新闻信息许可证.*
    |\d{1,2}:\d\d(,\ \d{1,2}-[a-z]{3}-20\d\d)?
    |[（(\[【]?(责任编辑|责编|编辑)[:：].{0,30}|来源[:：].{0,20}|发布[:：][\d\s:-]+|【纠错】.*|【责任编辑.*
    |点击右上角微信好友|朋友圈|微信|微博|快手|请使用浏览器分享功能进行分享|分享到[:：]?|手机看|分享让更多人看到|点击播报本文.*|订阅已订阅.*|字号|小字号
    |编导[:：].{0,20}|新华社音视频部制作|长按二维码|关注精彩内容|点击进入专题.*|评论|关注|分享|收藏|打开|搜索|返回顶部|打开客户端体验更多服务""")
# The last words of a menu: the article starts after them
_START = re.compile(r"(分享到[:：]?|手机看|正文|显示与隐藏侧边栏|点击播报本文.*|订阅已订阅.*|请使用浏览器分享功能进行分享|share - wechat)", re.I)
# The first words after the article: nothing below them belongs to it
_END = re.compile(r"""(?ix)
    推荐阅读|热门推荐|推荐新闻|热门排行|相关阅读|相关新闻|延伸阅读|阅读下一篇[:：]?.*|更多猛料.*|更多精彩资讯请.*|客户端下载|分享让更多人看到
    |related\ (news|stories|articles)|most\ (popular|read)|search\ trends|download\ our\ app|copyright\ (©|\d{4}).*|.{0,40}版权所有.{0,20}
    |[“"]?特别声明[:：].*|notice:\ the\ content\ above.*""")
# A photo credit at the end of a line. Photo stories have no other text
_CREDIT = re.compile(r"(摄|摄影报道|供图)[）)]?$")
# Words that show a row of short lines is a menu, and not a poem or a list
_NAV = {"首页", "国际", "军事", "评论", "图片", "视频", "更多", "登录", "要闻", "english", "home", "news", "photo", "world", "business", "opinion", "sports", "culture", "travel", "politics"}
_DATELINE = re.compile(r"[a-z]+ \d{1,2}, 20\d\d( [\d:]+)?( ?[ap]m)?( [a-z]{2,4})?|20\d\d[-年/]\d{1,2}[-月/]\d{1,2}日?[\s\d:]*", re.I)
MENU_RUN = 12  # this many short lines in a row are a menu


def enough(body):
    """Whether this is a text and not a stray line. Chinese says the same in fewer characters."""
    return len(body) >= (15 if _HAN.search(body) else 60)


def _sentence(line):
    """A real sentence, as opposed to a menu word or a headline."""
    if _CREDIT.search(line) and len(line) >= 15 and re.search(r"[，。]", line):
        return True
    return len(line) >= (25 if _HAN.search(line) else 70) and not _LINE.fullmatch(line) and bool(re.search(r"[。，；！？.,;!?]", line))


def _same(line, title):
    a, b = (re.sub(r"\W", "", x).lower() for x in (line, title))
    return bool(b) and a.startswith(b) and len(a) <= len(b) + 12


def _menu(line):
    return len(line) <= (12 if _HAN.search(line) else 28) and not re.search(r"[。，；！？!?“”]|\.$", line)


def _run(lines):
    n = 0
    while n < len(lines) and _menu(lines[n]):
        n += 1
    return n if n >= MENU_RUN and sum(x.lower() in _NAV for x in lines[:n]) >= 2 else 0


def _captions(lines):
    """Photo captions with their credits, which some sites put at the very end, below a list of other stories."""
    n = len(lines)
    while n and (_CREDIT.search(lines[n - 1]) or lines[n - 1].endswith("。")):
        n -= 1
    return lines[n:] if any(_CREDIT.search(x) for x in lines[n:]) else []


def clean(body, title="", link_texts=()):
    """The article without website text. link_texts: the words of every link on the page, when it is at hand."""
    lines = []
    for n, line in enumerate(body.split("\n")):
        line = line.replace("\\|", "|").strip()
        if n < 3 and line.count("|") >= 3:  # a page laid out as a table; later tables can be part of the article
            lines += line.split("|")
        else:
            lines.append(line)
    lines = [x for x in (" ".join(line.split()) for line in lines) if re.search(r"\w", x)]

    links = {" ".join(t.split()) for t in link_texts}
    linked = [x for x in lines if x.removeprefix("- ") in links and not _sentence(x)]
    if len(linked) >= 3:  # a menu or a list of other stories
        lines = [x for x in lines if x not in linked]

    first = next((n for n, x in enumerate(lines) if _sentence(x)), len(lines))
    starts = [n for n, x in enumerate(lines[:first]) if _START.fullmatch(x)]
    if starts:
        lines = lines[starts[-1] + 1:]
    lines = lines[_run(lines):]
    end = next((n for n, x in enumerate(lines) if _END.fullmatch(x)), None)
    if end is not None:
        rest, lines = lines[end:], lines[:end]
        if not enough("".join(x for x in lines if not _LINE.fullmatch(x))):
            lines += _captions(rest)
    lines = lines[:len(lines) - _run(lines[::-1])]
    lines = [x for x in lines if not _LINE.fullmatch(x.removeprefix("- "))]
    # The headline and the date again, above the text
    while len(lines) > 1 and (_same(lines[0], title) or _DATELINE.fullmatch(lines[0])):
        lines.pop(0)
    return "\n".join(lines)
