"""Requests to Groq, kept under the limits of the account. Used by the worker only, from one thread."""
import datetime as dt
import json
import logging
import re
import time

import httpx

from . import config, db

log = logging.getLogger("groq")
URL = "https://api.groq.com/openai/v1/chat/completions"
CONTACT = "Contact Ujjwal <3"
_recent = []   # (time, tokens) of the past minute
_not_before = 0.0


class BadReply(Exception):
    """The answer could not be used, or this request can never work. The caller decides whether to try again."""


class Unavailable(Exception):
    """Groq cannot be used for now. The reason is already saved for the dashboard (see note())."""
    def __init__(self, kind, detail, seconds):
        super().__init__(detail)
        self.kind, self.detail, self.seconds = kind, detail, seconds


NOTES = {
    "daily": "The summary is waiting for Groq's daily limit.",
    "busy": "The summary is waiting, because Groq is busy.",
    "key": "Groq did not accept GROQ_API_KEY. Check the key in the settings.",
    "model": "Groq cannot use the model in GROQ_MODEL for the summaries. Choose another one in the settings.",
}


def enabled():
    return bool(config.GROQ_API_KEY)


def note():
    """{'kind', 'text'} for the dashboard when Groq cannot be used, otherwise None. Never a raw error."""
    kind = db.setting("groq_note", "") if enabled() else ""
    return {"kind": kind, "text": f"{NOTES[kind]} {CONTACT}"} if kind in NOTES else None


def stop(kind, detail, seconds):
    db.save_setting("groq_note", kind)
    return Unavailable(kind, detail, seconds)


def tokens(text):
    """A careful estimate: about 3.5 letters per token in English, and one Chinese character per token."""
    wide = sum(ord(c) > 0x2E7F for c in text)
    return wide + int((len(text) - wide) / 3.5) + 1


def reserved():
    """What the daily summary must leave for the weekly report. The daily limit may look back 24 hours, so Sunday counts too."""
    now = dt.datetime.now(config.TIMEZONE).date()
    if now.weekday() not in (6, 0):
        return 0, 0
    monday = now - dt.timedelta(days=6 if now.weekday() == 6 else 7)
    over = dt.datetime.combine(monday + dt.timedelta(days=7), dt.time(), config.TIMEZONE)
    # A report asked for by hand before the week was over does not count: Monday's is still to come (see weekly.queue_due)
    done = db.one("SELECT 1 FROM weekly WHERE start = %s AND requested_at >= %s AND state IN ('done', 'failed')", (monday, over))
    return (0, 0) if done else (config.GROQ_WEEKLY_TOKENS, config.GROQ_WEEKLY_REQUESTS)


def room(purpose):
    """Tokens and requests left for the past 24 hours."""
    used = db.one("SELECT coalesce(sum(tokens), 0) AS t, count(*) AS n FROM groq_calls WHERE at > now() - interval '24 hours'")
    keep = reserved() if purpose == "daily" else (0, 0)
    return config.GROQ_TPD - used["t"] - keep[0], config.GROQ_RPD - used["n"] - keep[1]


PLAIN = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2011": "-"})  # curly quotes print with a wide gap in the PDF font


def seconds(text):
    """'2m59.56s' or '7.5' as seconds."""
    if re.fullmatch(r"[\d.]+", text or ""):
        return float(text)
    return sum(float(n) * {"ms": .001, "s": 1, "m": 60, "h": 3600, "d": 86400}[u] for n, u in re.findall(r"([\d.]+)(ms|[smhd])", text or ""))


def _pace(need):
    """Wait until the request fits in this minute."""
    while True:
        now = time.monotonic()
        _recent[:] = [r for r in _recent if now - r[0] < 61]
        full = len(_recent) >= config.GROQ_RPM or (_recent and sum(t for _, t in _recent) + need > config.GROQ_TPM)
        wait = max(_not_before - now, 61 - (now - _recent[0][0]) if full else 0)
        if wait <= 0:
            return
        time.sleep(min(wait, 61))


def ask(system, text, schema, purpose, max_tokens=2000):
    """One request. Returns the answer as a dict that follows the JSON schema (every field required, no others allowed).
    purpose: 'daily' or 'weekly'. Input and max_tokens together must stay under GROQ_TPM.
    Raises BadReply or Unavailable, never anything from httpx."""
    global _not_before
    need = tokens(system) + tokens(text) + tokens(json.dumps(schema)) + max_tokens
    if need > config.GROQ_TPM:
        raise BadReply(f"the request needs {need} tokens, over the limit per minute")
    left, requests = room(purpose)
    if need > left or requests < 1:
        raise stop("daily", "the daily allowance is used up", 900)
    body = {"model": config.GROQ_MODEL, "temperature": 0.2, "max_completion_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": text}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema}}}
    if "gpt-oss" in config.GROQ_MODEL:
        body["reasoning_effort"] = "low"
    detail = ""
    for attempt in range(4):
        _pace(need)
        _recent.append((time.monotonic(), need))
        try:
            r = httpx.post(URL, json=body, headers={"Authorization": f"Bearer {config.GROQ_API_KEY}"}, timeout=120)
        except httpx.HTTPError as e:
            detail = type(e).__name__
            if isinstance(e, httpx.ReadTimeout):  # Groq had the request and may have counted it in full
                db.q("INSERT INTO groq_calls (purpose, tokens) VALUES (%s, %s)", (purpose, need))
            _not_before = time.monotonic() + 10 * (attempt + 1)
            continue
        except UnicodeError:  # a key pasted with a wrong character cannot even be sent
            raise stop("key", "GROQ_API_KEY holds a character that is not allowed", 900) from None
        try:
            data = r.json()
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        used = (data.get("usage") or {}).get("total_tokens") or (need if r.status_code == 200 else 0)
        # A refused request still counts as a request, not as tokens. Unknown use is counted in full. Failures on Groq's
        # side are not counted, or an outage of a few hours would use up the requests of the day
        if r.status_code < 500:
            db.q("INSERT INTO groq_calls (purpose, tokens) VALUES (%s, %s)", (purpose, used))
        _recent[-1] = (_recent[-1][0], used)
        if r.status_code == 200:
            if r.headers.get("x-ratelimit-remaining-tokens", "").isdigit() and int(r.headers["x-ratelimit-remaining-tokens"]) < need:
                _not_before = time.monotonic() + min(seconds(r.headers.get("x-ratelimit-reset-tokens")), 61)
            db.save_setting("groq_note", "")
            try:
                choice = data["choices"][0]
                if choice.get("finish_reason") == "length":
                    raise BadReply("the answer was cut off")
                answer = json.loads(choice["message"]["content"])
            except (KeyError, IndexError, TypeError, ValueError, AttributeError):
                raise BadReply("the answer was not in the expected form") from None
            if not isinstance(answer, dict):
                raise BadReply("the answer was not in the expected form")
            return answer
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        code, detail = str(error.get("code") or ""), f"HTTP {r.status_code} {error.get('message') or ''}"[:300]
        if r.status_code == 404 or code.startswith("model_"):  # withdrawn, or not open to this account (a 403)
            raise stop("model", detail, 900)
        # A model without strict answers refuses every request. That is a wrong setting, not a bad story
        if r.status_code == 400 and code != "json_validate_failed" and re.search(r"not support.*(response.?format|json.?schema|structured)|"
                                                                               r"(response.?format|json.?schema|structured).*not support", detail, re.I | re.S):
            raise stop("model", detail, 900)
        if r.status_code in (401, 403):
            raise stop("key", detail, 900)
        if r.status_code == 429:
            wait = seconds(r.headers.get("retry-after")) or 30
            if wait > 180 or re.search(r"per day|\bTPD\b|\bRPD\b", detail):
                raise stop("daily", detail, wait)
            _not_before = time.monotonic() + wait
        elif r.status_code >= 500:
            _not_before = time.monotonic() + 10 * (attempt + 1)
        else:  # too large, or an answer that broke the schema
            raise BadReply(detail)
    raise stop("busy", detail, 300)
