"""PDF and Excel files of what the dashboard shows."""
import datetime as dt
import functools
import io
import itertools
import pathlib
import threading
import unicodedata

from fontTools.ttLib import TTFont
from fpdf import FPDF
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font

from . import config

FONTS = {"": "NotoSansSC-Regular.ttf", "B": "NotoSansSC-Bold.ttf"}  # put in place by models/get.py
INK, MUTE, LINK, RED = (22, 50, 74), (76, 99, 116), (27, 92, 136), (211, 18, 31)  # as in style.css
_one_at_a_time = threading.Lock()  # each PDF needs about 100 MB while it is made


def _font(style):
    return pathlib.Path(config.TRANSLATION_MODEL_DIR) / FONTS[style]


def available():
    return all(_font(s).is_file() for s in FONTS)


@functools.cache
def _letters():
    with TTFont(_font(""), lazy=True) as f:
        return frozenset(f.getBestCmap())


PLAIN = str.maketrans("ŁłĐđØøıĦħŦŧ", "LlDdOoiHhTt")  # letters that cannot be taken apart into a letter and an accent


def printable(text):
    """Replace characters the font does not have: ő becomes o, and emoji are left out."""
    out = []
    for c in text or "":
        if ord(c) in _letters():
            out.append(c)
        elif c.isspace():
            out.append(" ")
        else:
            out += [d for d in unicodedata.normalize("NFKD", c.translate(PLAIN)) if ord(d) in _letters() and not unicodedata.combining(d)]
    return "".join(out)


def day(d):
    return f"{d.day} {d:%B %Y}" if d else "undated"


class Pdf(FPDF):
    def __init__(self, title):
        super().__init__(format="A4")
        self.set_margins(18, 16, 18)
        self.set_auto_page_break(True, 18)
        for style in FONTS:
            self.add_font("Noto", style, _font(style))
        self.name = printable(title)
        self.set_title(self.name)
        self.set_creator("ChinaLens")
        self.add_page()

    def footer(self):
        self.set_y(-12)
        self.set_font("Noto", "", 8)
        self.set_text_color(*MUTE)
        self.cell(0, 5, f"ChinaLens, page {self.page_no()}", align="R")

    def line_of(self, text, size=10, style="", color=INK, link="", gap=1.5, chinese=False, dot=False):
        """dot: a red dot after the text, which marks a machine translation as on the dashboard."""
        text = printable(text).strip()
        if not text:
            return
        self.set_font("Noto", style, size)
        self.set_text_color(*color)
        self.multi_cell(0, size * 0.52, text, align="L", link=link, new_x="END" if dot else "LMARGIN",
                        new_y="LAST" if dot else "NEXT", wrapmode="CHAR" if chinese else "WORD")
        if dot:
            self.red_dot(self.get_x() + 1, size * 0.52)
            self.ln(size * 0.52)
        self.ln(gap)

    def red_dot(self, x, height):
        self.set_fill_color(*RED)
        self.ellipse(x, self.get_y() + height / 2 - 0.9, 1.8, 1.8, style="F")

    def key(self):
        """Say what the red dot means. A file is read away from the dashboard and its Usage window."""
        self.red_dot(self.l_margin + 1, 9.5 * 0.52)
        self.set_x(self.l_margin + 4)
        self.line_of("Machine translated, without human review. Check the original before quoting it.", 9.5, color=MUTE)

    def address(self, url):
        self.line_of(url, 8.5, color=LINK, link=url, chinese=True)  # addresses may break anywhere

    def paragraphs(self, text, chinese=False):
        for p in text.split("\n"):
            self.line_of(p, 10.5, gap=2.2, chinese=chinese)

    def rule(self):
        self.set_draw_color(205, 210, 212)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.ln(3)


def headline(story, article):
    return story["title_en"] or article["title_en"] or article["title"]


def address(article):
    return article["link"] or article["url"]


def _now():
    return f"{dt.datetime.now(config.TIMEZONE):%d %B %Y, %H:%M} ({config.TIMEZONE})"


def report_pdf(title, subtitle, groups, cut):
    """groups: (section name, stories). Every story has its articles under 'items', the main one first."""
    with _one_at_a_time:
        p, n = Pdf(f"{title}, {subtitle}"), sum(len(s) for _, s in groups)
        p.line_of(title, 19, "B")
        p.line_of(f"{subtitle}. {n} {'story' if n == 1 else 'stories'}. Exported {_now()}.", 9.5, color=MUTE)
        if cut:
            p.line_of("Only the first 400 stories are included. Choose a day or category to export the rest.", 9.5, color=MUTE)
        if any((s["items"][0]["title_en"] and not s["title_en"]) or (s["items"][0]["excerpt_en"] and not s["summary_en"]) for _, g in groups for s in g):
            p.key()
        for name, stories in groups:
            p.ln(3)
            if len(groups) > 1:
                p.line_of(name, 14.5, "B", gap=2)
            for s in stories:
                a = s["items"][0]
                if p.will_page_break(32):  # keep a headline together with its text
                    p.add_page()
                p.rule()
                p.line_of(headline(s, a), 11.5, "B", link=address(a), dot=bool(a["title_en"] and not s["title_en"]))
                if a["title_en"] or s["title_en"] and a["lang"] == "zh":
                    p.line_of(a["title"], 9.5, color=MUTE, chinese=True)
                text = s["summary_en"] or a["excerpt_en"] or a["excerpt"]
                if text:
                    p.line_of(text + ("" if s["summary_en"] else "…"), 10, dot=bool(a["excerpt_en"] and not a["title_en"] and not s["summary_en"]),
                              chinese=not s["summary_en"] and not a["excerpt_en"] and a["lang"] == "zh")
                p.line_of(f"{config.KINDS.get(a['kind'], a['kind'])}, {a['source']}, {day(s['published_on'])}", 9, color=MUTE, gap=0.5)
                p.address(address(a))
        return bytes(p.output())


def story_pdf(s, arts):
    with _one_at_a_time:
        a, translated = arts[0], bool(arts[0]["body_en"])
        p = Pdf(headline(s, a))
        dotted = bool(a["title_en"] and not s["title_en"])
        p.line_of(headline(s, a), 17, "B", gap=2, dot=dotted)
        if headline(s, a) != a["title"]:
            p.line_of(a["title"], 11, color=MUTE, chinese=True)
        p.line_of(f"{config.CATEGORIES.get(s['category'], 'No category')}, {day(s['published_on'])}. Exported {_now()}.", 9.5, color=MUTE)
        if dotted or translated:
            p.key()
        p.ln(2)
        p.line_of("Published by" if len(arts) == 1 else f"Reports on this story ({len(arts)})", 12.5, "B")
        for x in arts:
            p.line_of(f"{x['source']}, {config.KINDS.get(x['kind'], x['kind'])}, {day(x['published_on'])}", 10, gap=0.3)
            p.address(address(x))
        if s["summary_en"]:
            p.line_of("Summary", 12.5, "B")
            p.line_of(f"Written by AI ({s['classified_by']}). Check the original before quoting it.", 9.5, color=MUTE)
            p.paragraphs(s["summary_en"])
        if a["body"] and (translated or a["lang"] == "zh"):
            p.ln(2)
            p.line_of("English text", 12.5, "B", dot=translated)
            if translated:
                if len(a["body"]) > config.MAX_TRANSLATE_CHARS:
                    p.line_of("Only the first part of this long article was translated.", 9.5, color=MUTE)
                p.paragraphs(a["body_en"])
            else:
                p.line_of("No English translation of this text was available when this file was made.", 10, color=MUTE)
        p.ln(2)
        if a["body"]:
            p.line_of("Original text" + (" (Chinese)" if a["lang"] == "zh" else ""), 12.5, "B")
            p.paragraphs(a["body"], chinese=a["lang"] == "zh")
        else:
            p.line_of("Only the headline was saved for this story. Open the link above for the full text.", 10, color=MUTE)
        return bytes(p.output())


def period(start, finish):
    return f"from {day(start)} to {day(finish)}"


def _with_links(p, text, links, size=10.5):
    """Text followed by the names of its sources, which are links to the original articles. The addresses are never shown."""
    p.set_font("Noto", "", size)
    p.set_text_color(*INK)
    p.write(size * 0.52, printable(text).strip())
    for i, (name, url) in enumerate(links):
        p.set_font("Noto", "", size)
        p.set_text_color(*INK)
        p.write(size * 0.52, ", " if i else " ")
        p.set_font("Noto", "U", size)
        p.set_text_color(*LINK)
        name = printable(name).strip() or "Source"
        if p.get_x() + p.get_string_width(name.split()[0]) + 2 * p.c_margin + 0.1 > p.w - p.r_margin:
            p.ln(size * 0.52)  # otherwise write() splits the first word at the end of a line
        p.write(size * 0.52, name, link=url)
    p.set_font("Noto", "", size)
    p.ln(size * 0.52)


def _tldr(p, lines):
    """What happened, in short numbered lines. An older weekly report has one paragraph instead."""
    p.line_of("TL;DR", 13.5, "B", gap=1.5)
    for n, text in enumerate(lines, 1):
        p.line_of(f"{n}. {text}" if len(lines) > 1 else text, 10.5, gap=1.2)


def _height(p, x):
    """Room for one entry, so that it stays in one piece."""
    p.set_font("Noto", "", 10.5)
    words = printable(x["text"] + " " + ", ".join(n for n, _ in x["sources"]))
    lines = p.multi_cell(0, 5.5, words, dry_run=True, output="LINES")
    return min(80, 8 + 5.5 * len(lines))


def weekly_pdf(start, finish, brief, groups, connections):
    """groups: (category name, developments with date, text and sources). Empty parts are left out by the caller or here."""
    # Numbered through all categories, so a reader knows how far they are
    count = itertools.count(1)
    groups = [(name, [{**x, "text": f"{next(count)}. {x['text']}"} for x in found]) for name, found in groups]
    connections = [{**x, "text": f"{n}. {x['text']}"} for n, x in enumerate(connections, 1)]
    with _one_at_a_time:
        p = Pdf(f"Weekly summary: {period(start, finish)}")
        p.line_of(p.name, 15, "B", gap=4)
        if brief:
            _tldr(p, brief.split("\n"))
        if groups:
            _section(p, "Main developments", 13.5, 26 + _height(p, groups[0][1][0]))
        for name, found in groups:
            _section(p, name, 11.5, 10 + _height(p, found[0]))
            p.rule()
            for x in found:
                if p.will_page_break(_height(p, x)):
                    p.add_page()
                p.line_of(day(x["date"]), 9, color=MUTE, gap=0.4)
                _with_links(p, x["text"], x["sources"])
                p.ln(3)
        if connections:
            _section(p, "Possible connections", 13.5, 20 + _height(p, connections[0]))
            p.rule()
            for x in connections:
                if p.will_page_break(_height(p, x) + 8):
                    p.add_page()
                p.line_of(x["label"].capitalize(), 10, "B", gap=0.4)
                _with_links(p, x["text"], x["sources"])
                p.ln(0.8)
                p.line_of(f"Shared fact: {x['shared_fact']}", 9.5, color=MUTE, gap=3.5)
        return bytes(p.output())


def daily_pdf(d, brief, groups):
    """brief: short lines. groups: (category name, numbered points with text and sources)."""
    with _one_at_a_time:
        p = Pdf(f"Daily summary: {day(d)}")
        p.line_of(p.name, 15, "B", gap=4)
        if brief:
            _tldr(p, brief)
            _section(p, "Full summary", 13.5, 40)
        for name, found in groups:
            _section(p, name, 11.5, 10 + _height(p, found[0]))
            p.rule()
            for x in found:
                if p.will_page_break(_height(p, x)):
                    p.add_page()
                _with_links(p, x["text"], x["sources"])
                p.ln(2.5)
        return bytes(p.output())


def _section(p, name, size, needed):
    """A heading, on the next page if its first entry does not fit below it."""
    if p.will_page_break(needed):
        p.add_page()
    else:
        p.ln(3)
    p.line_of(name, size, "B", gap=1.2)


def report_xlsx(stories):
    book = Workbook()
    sheet = book.active
    sheet.title = "Stories"
    sheet.append(["Headline", "Link"])
    for c in sheet[1]:
        c.font = Font(bold=True)
    for row, s in enumerate(stories, 2):
        a = s["items"][0]
        c = sheet.cell(row, 1, ILLEGAL_CHARACTERS_RE.sub("", headline(s, a)))
        c.data_type = "s"  # text from a website must never run as a formula
        c = sheet.cell(row, 2, address(a))
        c.data_type = "s"
        c.hyperlink = address(a)
        c.style = "Hyperlink"
    sheet.column_dimensions["A"].width, sheet.column_dimensions["B"].width = 95, 80
    sheet.freeze_panes = "A2"
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()
