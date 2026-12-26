"""Keyword matching and duplicate detection."""
import datetime as dt
import hashlib
import re

import numpy as np
from datasketch import MinHash, MinHashLSH

from . import config, db
from .extract import language

PERM, NEAR = 128, 0.7
TITLE_NEAR = 0.7  # share of headline words two reports of one event have in common
STOP = set("a an the of in on at to for and or with from by as is are was its s".split())
# Headlines that differ in one of these words describe different events
CONTRAST = set("east eastern south southern west western north northern central first second third fourth army navy air rocket 东 南 西 北 海 陆 空".split())
SCHEME = "affine32"  # fixed, so saved signatures stay comparable after upgrades


# A story must mention China or its forces in the headline or opening lines
_ANCHOR = re.compile(
    r"\b(China|Chinese|Beijing|Xi Jinping|PLA|PLAN|PLAAF|PLARF|Taiwan|Taiwanese|Taipei|Diaoyu|Nansha|Xisha|Huangyan Dao|Ren'ai Jiao)\b"
    r"|\b(Eastern|Southern|Western|Northern|Central) Theat(?:er|re) Command\b"
    r"|中国|中國|我国|我军|我海军|我空军|中方|中共|解放军|解放軍|共军|共軍|(?:东|南|西|北|中)部(?:战区|戰區)|集团军|武警|火箭军|中央军委"
    r"|某(?:旅|团|营|连|部|支队|大队|基地)|(?<![\u4e00-\u9fff])国防部|(?<!國)國防部|台湾|台灣|台海|臺灣|两岸|兩岸|钓鱼岛|黄岩岛|仁爱礁|辽宁舰|山东舰|福建舰|遼寧號")
# Names of outlets and datelines mention China without the story being about it
_BOILERPLATE = re.compile(
    r"China Daily|China Military Online|China News Service|China\.org\.cn|中国日报|中国军网|中国新闻网|中国新闻社|中国网|中国青年报"
    r"|^\s*[A-Z][A-Z .,'-]{2,40}, [A-Z][a-z]{2,8}\.? \d{1,2} \(\w+\)", re.M)


def lead(title, body, lang):
    return f"{title}\n{body[:250 if lang == 'zh' else 700]}"


def clean_title(title):
    """Drop the site's name from the end of a headline, such as ' - Example News' or '_Military_Example'."""
    t = " ".join(title.split())
    while m := re.search(r"\s*(?:[|_｜丨]|\s[-–—]\s|-(?=[^-]*(?:网|Xinhua)$))\s*[^|_｜丨]{1,30}$", t):
        if m.start() < 8:
            break
        t = t[:m.start()]
    return t

_RUNS = re.compile(r"[a-z0-9]+")


class Matcher:
    def __init__(self, keywords):
        self.kw = {k["id"]: k for k in keywords}
        self.en, self.zh, self.ignore = [], [], {}
        self.first, self.always = {}, []  # places in self.en by the first word of the term, and those tried on every text
        for k in keywords:
            if k["en"].strip():
                words = re.escape(k["en"].strip()).replace(r"\ ", r"[\s\-]+")
                # Acronyms such as PLA or LAC must match in capitals
                flags = 0 if re.fullmatch(r"[A-Z0-9\-]+", k["en"]) else re.I
                plural = "" if re.search(r"[sS\d]$", k["en"]) else "s?"
                self.en.append((k["id"], re.compile(rf"(?<![\w-]){words}{plural}(?![\w])", flags)))
                runs = _RUNS.findall(k["en"].casefold())
                if runs and not k.get("ignore"):  # cutting out an ignored phrase can uncover new words
                    for word in (runs[0], runs[0] + "s") if len(runs) == 1 else runs[:1]:
                        self.first.setdefault(word, []).append(len(self.en) - 1)
                else:
                    self.always.append(len(self.en) - 1)
            if k.get("ignore"):
                self.ignore[k["id"]] = re.compile("|".join(re.escape(p.strip()) for p in k["ignore"].split("|") if p.strip()), re.I)
            if k["zh"].strip():
                self.zh.append((k["id"], k["zh"].strip()))

    def match(self, title, body, lang):
        """Return matched keyword ids, and whether together they are a strong enough signal."""
        if title.isupper() and len(title.split()) > 3:
            title = title.title()  # in a headline all in capitals, PLAN is the ordinary word
        top = lead(title, body, lang)
        ids, near = self.find(f"{title}\n{body}", lang), self.find(top, lang)
        score = lambda found: sum(self.kw[i]["weight"] for i in found)
        # One strong keyword deep in a long article is usually a passing mention
        strong = score(near) >= 2 or score(near) >= 1 and score(ids) >= 4
        return ids, strong and bool(_ANCHOR.search(_BOILERPLATE.sub(" ", top)))

    def find(self, text, lang):
        def hit(i, test):
            return test(self.ignore[i].sub(" ", text)) if i in self.ignore else test(text)
        # Only terms whose first word is in the text can match. This keeps thousands of keywords fast
        near = {n for w in set(_RUNS.findall(text.casefold())) & self.first.keys() for n in self.first[w]}
        ids = [i for i, rx in (self.en[n] for n in sorted(near.union(self.always))) if hit(i, rx.search)]
        if lang == "zh":
            seen = set(ids)
            ids += [i for i, z in self.zh if i not in seen and z in text and hit(i, lambda t: z in t)]
        return ids

    def category(self, ids, title="", known=None):
        """Where a story belongs. Context keywords cannot get a story collected, but here they count like supporting ones."""
        score, known = {}, known or config.CATEGORIES
        top = set(self.find(title, "zh"))  # whole words, so that AI does not count as in the headline because of "Taiwan"
        for i in ids:
            k = self.kw[i]
            if k["category"] not in known:  # general context, or a category just removed
                continue
            score[k["category"]] = score.get(k["category"], 0) + max(k["weight"], 1) * (4 if i in top else 1)
        return max(score, key=score.get) if score else None


def load_matcher():
    return Matcher(db.q("SELECT * FROM keywords WHERE enabled"))


def normal(text):
    return re.sub(r"[\W_]+", " ", text.lower()).strip()


REGULAR = re.compile(r"press conference|briefing|bulletin|activities in the (?:waters|sea)|例行记者会|记者会|新闻发布会|共軍|共机|军情动态|動態", re.I)


def title_words(title):
    """The words of a headline, or pairs of characters in Chinese. None when it is too short to compare."""
    t = re.sub(r"^(?:update|xinhua news|breaking|视频|快讯)\s*[:|：]\s*", "", clean_title(title), flags=re.I)
    t = normal(t)
    if language(t) == "zh":
        t = t.replace(" ", "")
        out = {t[i:i + 2] for i in range(len(t) - 1)} | set(re.findall(r"\d+", t)) | (CONTRAST & set(t))
        return out if len(t) >= 10 else None
    out = {w for w in t.split() if w not in STOP}
    return out if len(out) >= 4 else None


def digits(words):
    return {w for w in words if w.isdigit()}


def text_hash(title, body):
    # Short items (video captions, headline-only) need the title to tell them apart
    basis = normal(body) if len(body) > 300 else normal(title) + "|" + normal(body)
    return hashlib.sha256(basis.encode()).hexdigest()


def signature(body, lang):
    t = normal(body)
    if lang == "zh":
        t = t.replace(" ", "")
        grams = {t[i:i + 4] for i in range(len(t) - 3)}
    else:
        w = t.split()
        grams = {" ".join(w[i:i + 3]) for i in range(len(w) - 2)}
    if len(grams) < 40:
        return None  # too short to compare safely
    m = MinHash(num_perm=PERM, scheme=SCHEME)
    m.update_batch([g.encode() for g in grams])
    return m


def numbers(body):
    return sorted(set(re.findall(r"\d+(?:\.\d+)?", body)))[:200]


def same_figures(a, b):
    """Daily bulletins reuse the same wording with new figures: those are different stories."""
    a, b = set(a), set(b)
    return len(a | b) < 3 or len(a & b) / len(a | b) >= 0.6


class Duplicates:
    """Finds the story an article belongs to, looking back over recent articles."""

    def __init__(self, days=10):
        self.lsh = MinHashLSH(threshold=NEAR, num_perm=PERM)
        self.items, self.titles = {}, {}
        for r in db.q("""SELECT story_id, title, coalesce(published_on, fetched_at::date) AS day FROM articles
                         WHERE fetched_at > now() - make_interval(days => %s)""", (days,)):
            self.add_title(r["story_id"], r["title"], r["day"])
        for r in db.q("""SELECT id, story_id, minhash, numbers FROM articles
                         WHERE minhash IS NOT NULL AND fetched_at > now() - make_interval(days => %s)""", (days,)):
            self.add(r["id"], r["story_id"], self.load(r["minhash"]), r["numbers"])

    @staticmethod
    def dump(m):
        return m.hashvalues.astype(">u8").tobytes()

    @staticmethod
    def load(b):
        return MinHash(num_perm=PERM, scheme=SCHEME, hashvalues=np.frombuffer(b, dtype=">u8").astype(np.uint64))

    def add(self, article_id, story_id, m, nums):
        self.lsh.insert(article_id, m)
        self.items[article_id] = (story_id, m, nums)

    def add_title(self, story_id, title, day):
        words = title_words(title)
        if words:
            self.titles.setdefault(day, []).append((words, story_id))

    def same_event(self, title, day):
        """A story whose headline, within a day, says nearly the same thing. Regular bulletins are kept apart."""
        words = title_words(title)
        if not words or REGULAR.search(title):
            return None
        best = (TITLE_NEAR, None)
        for d in (day, day - dt.timedelta(days=1), day + dt.timedelta(days=1)):
            for other, story in self.titles.get(d, []):
                shared = len(words & other) / len(words | other)
                if shared >= best[0] and words & CONTRAST == other & CONTRAST and digits(words) == digits(other):
                    best = (shared + 1e-9, story)
        return best[1]

    def find(self, digest, m, nums):
        r = db.one("SELECT story_id FROM articles WHERE text_hash = %s LIMIT 1", (digest,))
        if r:
            return r["story_id"]
        best = None
        for key in (self.lsh.query(m) if m else []):
            story, other, other_nums = self.items[key]
            score = m.jaccard(other)
            if score >= NEAR and same_figures(nums, other_nums) and (not best or score > best[0]):
                best = (score, story)
        return best[1] if best else None
