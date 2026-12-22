"""Offline Chinese-to-English machine translation. Runs on the CPU, inside the worker, and calls no outside service."""
import json
import logging
import pathlib
import re

from . import config, db

log = logging.getLogger("translate")

NAME = "OPUS-MT zh-en"
VERSION = 2  # raised when the glossary changes enough to translate older stories again (see upgrade in db.py)
NEEDED = ("config.json", "model.bin", "shared_vocabulary.json", "source.spm", "target.spm")
HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
HAN_SQL = "[\u3400-\u4dbf\u4e00-\u9fff]"
MAX_PIECE = 160  # characters; long sentences are cut at a comma, because quality drops with length
_END = re.compile(r"[^。！？!?；;…]*(?:[。！？!?；;…]+[”’」』）)】》\"]*|$)")
_COMMA = re.compile(r"[^，,、：:]*(?:[，,、：:]+|$)")

# Defence terms the model gets wrong, put into English before it sees them. Longer terms first
GLOSSARY = [(re.compile(p), e) for p, e in (
    (r"歼击?-?(?=\d)", "J-"), (r"殲-?(?=\d)", "J-"), (r"轰-?(?=\d)", "H-"), (r"轟-?(?=\d)", "H-"), (r"运-?(?=\d)", "Y-"),
    (r"直-?(?=\d)", "Z-"), (r"空警-?(?=\d)", "KJ-"), (r"攻击-?(?=\d)", "GJ-"), (r"无侦-?(?=\d)", "WZ-"),
    (r"(?:东风|東風)-?(?=\d)", "DF-"), (r"巨浪-?(?=\d)", "JL-"), (r"(?:鹰击|鷹擊)-?(?=\d)", "YJ-"),
    (r"(?:红旗|紅旗)-?(?=\d)", "HQ-"), (r"(?:长剑|長劍)-?(?=\d)", "CJ-"), (r"霹雳-?(?=\d)", "PL-"),
    (r"我?(?:钓鱼岛|釣魚島)", "Diaoyu Islands"), (r"我?(?:黄岩岛|黃岩島)", "Huangyan Dao"), (r"我?(?:仁爱礁|仁愛礁)", "Ren'ai Jiao"),
    (r"解放军报|解放軍報", "PLA Daily"), (r"中国军网", "China Military Online"), (r"国防部网", "Ministry of National Defense website"),
    (r"中国国防报", "China Defense News"), (r"人民日报|人民日報", "People's Daily"), (r"新华社|新華社", "Xinhua"), (r"新华网", "Xinhuanet"),
    (r"环球时报|環球時報", "Global Times"), (r"中国日报", "China Daily"), (r"光明日报", "Guangming Daily"), (r"参考消息", "Reference News"),
    (r"央视", "CCTV"), (r"中国新闻社|中新社", "China News Service"),
    (r"共军|共軍", "PLA"), (r"國防部", "Ministry of National Defense"), (r"中外联合", "Sino-foreign joint "))]
# The model translates theatre commands as "war zones". That is corrected in the English
_THEATER = re.compile(r"\b(east|south|west|north|central)(?:ern)? (?:war ?zone|theat(?:er|re)(?: of war| command)?|battle ?(?:zone|field)|combat zone)s?\b", re.I)
_THEATER_NAMES = {"east": "Eastern", "south": "Southern", "west": "Western", "north": "Northern", "central": "Central"}
_SECTION = re.compile(r"\s*-{1,2}军事-?\s*$")  # the section name some sites add to a headline


def prepare(text):
    text = _SECTION.sub("", text)
    for pattern, english in GLOSSARY:
        text = pattern.sub(lambda m: " " + english if english.endswith("-") else f" {english} ", text)
    return text


def polish(chinese, english):
    english = re.sub(r"(?<=\w) +(['’]) +(?=\w)", r"\1", english.strip())  # the model writes "Party ' s"
    if re.search("[东南西北中東]部[战戰][区區]", chinese):
        english = _THEATER.sub(lambda m: _THEATER_NAMES[m[1].lower()] + " Theater Command", english)
    if re.search("钓鱼岛|釣魚島", chinese):
        english = re.sub(r"\bDia\w+ (?:Islands?|Dao)\b", "Diaoyu Islands", english)
    return english


def available():
    return config.TRANSLATE and all((pathlib.Path(config.TRANSLATION_MODEL_DIR) / f).is_file() for f in NEEDED)


def pieces(paragraph):
    """Cut a paragraph into sentences, and overlong sentences into clauses."""
    out = []
    for sentence in _END.findall(paragraph):
        if len(sentence) <= MAX_PIECE:
            out.append(sentence)
            continue
        part = ""
        for clause in _COMMA.findall(sentence):
            if part and len(part) + len(clause) > MAX_PIECE:
                out.append(part)
                part = ""
            part += clause
            while len(part) > MAX_PIECE:  # no punctuation at all
                out.append(part[:MAX_PIECE])
                part = part[MAX_PIECE:]
        out.append(part)
    return [p.strip() for p in out if p.strip()]


class Translator:
    def __init__(self):
        import ctranslate2
        import sentencepiece
        folder = pathlib.Path(config.TRANSLATION_MODEL_DIR)
        self.src = sentencepiece.SentencePieceProcessor(model_file=str(folder / "source.spm"))
        self.tgt = sentencepiece.SentencePieceProcessor(model_file=str(folder / "target.spm"))
        self.model = ctranslate2.Translator(str(folder), device="cpu", compute_type="int8",
                                            inter_threads=1, intra_threads=config.TRANSLATE_THREADS)

    def sentences(self, texts):
        if not texts:
            return []
        tokens = [self.src.encode(t, out_type=str) + ["</s>"] for t in map(prepare, texts)]
        out = self.model.translate_batch(tokens, beam_size=4, max_batch_size=1024, batch_type="tokens",
                                         max_input_length=512, max_decoding_length=400,
                                         repetition_penalty=1.1, no_repeat_ngram_size=6)
        return [polish(t, self.tgt.decode(r.hypotheses[0])) for t, r in zip(texts, out)]

    def texts(self, texts):
        """Translate several texts together, keeping their paragraphs. Parts without Chinese stay as they are."""
        cut = [[pieces(p) for p in text.split("\n")] for text in texts]
        todo = list(dict.fromkeys(s for text in cut for p in text for s in p if HAN.search(s)))
        done = dict(zip(todo, self.sentences(todo)))
        return ["\n".join(" ".join(done.get(s, s) for s in p) for p in text if p) for text in cut]

    def text(self, text):
        return self.texts([text])[0]


_loaded = None


def translator():
    global _loaded
    if _loaded is None:
        _loaded = Translator()
        log.info("translation model loaded")
    return _loaded


def unload():
    """Give the model's memory back while there is nothing to translate."""
    global _loaded
    _loaded = None


# Stories that matched no keywords are never shown, so they are not translated
_WAITING = f"""SELECT a.id, a.title, a.body FROM articles a JOIN stories s ON s.id = a.story_id
               WHERE s.status <> 'unmatched' AND a.translate_attempts < 3 AND (a.lang = 'zh' OR a.title ~ '{HAN_SQL}')"""


def step():
    """Translate the next few items: headlines first, then full texts, newest first. False when nothing is left."""
    rows = db.q(_WAITING + " AND a.title_en IS NULL ORDER BY a.id DESC LIMIT 16")
    if rows:
        _count_try(rows)
        for r, english in zip(rows, translator().texts([r["title"] for r in rows])):
            db.q("UPDATE articles SET title_en = %s, translated_by = %s, translate_attempts = 0, translate_version = %s WHERE id = %s",
                 (english, NAME, VERSION, r["id"]))
        return True
    rows = db.q(_WAITING + f" AND a.body_en IS NULL AND a.body ~ '{HAN_SQL}' ORDER BY a.id DESC LIMIT 1")
    if rows:
        _count_try(rows)
        for r in rows:
            db.q("UPDATE articles SET body_en = %s, translated_by = %s WHERE id = %s",
                 (translator().text(r["body"][:config.MAX_TRANSLATE_CHARS]), NAME, r["id"]))
        return True
    return _samples()


def _count_try(rows):
    """Counted before the work, so that a text which crashes the worker is not tried for ever."""
    db.q("UPDATE articles SET translate_attempts = translate_attempts + 1 WHERE id = ANY(%s)", ([r["id"] for r in rows],))


def _samples():
    """The sample articles on a source's page."""
    s = db.one("""SELECT id, checked_at, check_report FROM sources
                  WHERE check_report ? 'samples' AND NOT check_report ? 'translated' AND check_status <> 'checking' LIMIT 1""")
    if not s:
        return False
    report = s["check_report"]
    for a in report["samples"]:
        for k in ("title", "excerpt"):
            if a.get(k) and HAN.search(a[k]):
                a[k + "_en"] = translator().text(a[k])
    report["translated"] = True
    db.q("UPDATE sources SET check_report = %s WHERE id = %s AND checked_at IS NOT DISTINCT FROM %s",
         (json.dumps(report), s["id"], s["checked_at"]))
    return True
