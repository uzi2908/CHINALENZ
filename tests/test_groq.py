"""The Groq client: pacing, limits and errors, with a fake Groq and a fake clock. Nothing is sent and nothing sleeps."""
import datetime as dt
import json
import logging
import types

import httpx
import pytest
from test_core import close_pool, fresh  # noqa: F401  (fixtures)

from app import config, db, groq

KEY = "gsk_secret_test_key"
SCHEMA = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"], "additionalProperties": False}
LIMITS = {"GROQ_API_KEY": KEY, "GROQ_MODEL": "openai/gpt-oss-120b", "GROQ_RPM": 10, "GROQ_RPD": 100, "GROQ_TPM": 8000, "GROQ_TPD": 200000,
          "GROQ_WEEKLY_TOKENS": 40000, "GROQ_WEEKLY_REQUESTS": 12}
WEDNESDAY, SUNDAY, MONDAY = dt.date(2026, 12, 16), dt.date(2026, 12, 20), dt.date(2026, 12, 21)


def good(content='{"a": 1}', used=500, finish="stop", headers=None):
    return httpx.Response(200, headers=headers, json={"choices": [{"message": {"content": content}, "finish_reason": finish}], "usage": {"total_tokens": used}})


def bad(status, message="", code="", headers=None):
    return httpx.Response(status, headers=headers, json={"error": {"message": message, "type": "x", "code": code}})


class Fake:
    """Stands in for both httpx.post and the clock."""
    def __init__(self):
        self.now, self.replies, self.sent, self.at = 1000.0, [], [], []

    def sleep(self, seconds):
        assert 0 < seconds <= 61
        self.now += seconds

    def post(self, url, json, headers, timeout):
        assert url == groq.URL and headers == {"Authorization": f"Bearer {KEY}"}
        self.sent.append(json)
        self.at.append(self.now)
        reply = self.replies.pop(0) if self.replies else good()
        if isinstance(reply, Exception):
            raise reply
        return reply


def set_day(monkeypatch, day):
    noon = dt.datetime.combine(day, dt.time(12), config.TIMEZONE)
    fake = type("Clock", (dt.datetime,), {"now": classmethod(lambda cls, tz=None: noon)})
    monkeypatch.setattr(groq, "dt", types.SimpleNamespace(datetime=fake, timedelta=dt.timedelta, time=dt.time))


@pytest.fixture()
def api(fresh, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    f = Fake()
    monkeypatch.setattr(groq, "time", types.SimpleNamespace(monotonic=lambda: f.now, sleep=f.sleep))
    monkeypatch.setattr(httpx, "post", f.post)
    monkeypatch.setattr(groq, "_not_before", 0.0)
    groq._recent.clear()
    for name, value in LIMITS.items():
        monkeypatch.setattr(config, name, value)
    set_day(monkeypatch, WEDNESDAY)
    yield f
    groq._recent.clear()
    assert KEY not in caplog.text


def ask(purpose="daily", text="hello", **kw):
    return groq.ask("system", text, SCHEMA, purpose, **kw)


def calls():
    return [(r["purpose"], r["tokens"]) for r in db.q("SELECT purpose, tokens FROM groq_calls ORDER BY id")]


def stopped(kind, **kw):
    """Groq cannot be used, the dashboard says why, and the key is nowhere in the error."""
    with pytest.raises(groq.Unavailable) as e:
        ask(**kw)
    assert e.value.kind == kind and KEY not in repr(e.value) + str(e.value) + e.value.detail
    note = groq.note()
    assert note["kind"] == kind and note["text"] == f"{groq.NOTES[kind]} Contact Ujjwal <3"
    assert e.value.detail not in note["text"]
    return e.value


def refused(**kw):
    with pytest.raises(groq.BadReply) as e:
        ask(**kw)
    assert KEY not in repr(e.value) + str(e.value)
    return str(e.value)


def test_a_good_answer(api):
    assert ask() == {"a": 1} and calls() == [("daily", 500)] and groq.note() is None
    body = api.sent[0]
    assert body["model"] == "openai/gpt-oss-120b" and body["reasoning_effort"] == "low" and body["max_completion_tokens"] == 2000
    assert body["response_format"]["json_schema"] == {"name": "answer", "strict": True, "schema": SCHEMA}


def test_reasoning_effort_is_only_sent_to_models_that_know_it(api, monkeypatch):
    monkeypatch.setattr(config, "GROQ_MODEL", "other/model")
    ask()
    assert "reasoning_effort" not in api.sent[0]


def test_no_more_requests_a_minute_than_allowed(api, monkeypatch):
    monkeypatch.setattr(config, "GROQ_RPM", 3)
    for _ in range(7):
        ask()
    assert all(b - a >= 60 for a, b in zip(api.at, api.at[3:])) and api.at[2] == api.at[0]


def test_no_more_tokens_a_minute_than_allowed(api):
    api.replies = [good(used=5000), good(used=5000)]
    ask()
    ask()  # needs about 2,000 more: still fits
    assert api.at[1] == api.at[0]
    ask()  # 10,000 used by now
    assert api.at[2] - api.at[0] >= 60


def test_waits_when_groq_says_few_tokens_are_left(api):
    api.replies = [good(headers={"x-ratelimit-remaining-tokens": "100", "x-ratelimit-reset-tokens": "7.66s"})]
    ask()
    ask()
    assert api.at[1] - api.at[0] == pytest.approx(7.66)


def test_seconds_and_tokens():
    assert groq.seconds("2m59.56s") == pytest.approx(179.56) and groq.seconds("7.5") == 7.5 and groq.seconds("500ms") == .5
    assert groq.seconds("1h2m") == 3720 and groq.seconds("") == groq.seconds(None) == groq.seconds("soon") == 0
    assert groq.tokens("海军演习") == 5 and 28 <= groq.tokens("x" * 100) <= 40


def test_a_short_429_is_waited_out(api):
    api.replies = [bad(429, "Rate limit reached on tokens per minute (TPM)", headers={"retry-after": "7"})]
    assert ask() == {"a": 1}
    assert api.at[1] - api.at[0] == 7 and calls() == [("daily", 0), ("daily", 500)]  # refused: a request, but no tokens


def test_a_429_without_retry_after(api):
    api.replies = [bad(429, "Too many requests")]
    assert ask() == {"a": 1} and api.at[1] - api.at[0] == 30


@pytest.mark.parametrize("message", ("Limit reached on tokens per day (TPD): Limit 200000", "Limit reached on requests per day (RPD)"))
def test_a_daily_429_stops_at_once(api, message):
    api.replies = [bad(429, message, headers={"retry-after": "20"})]
    assert stopped("daily").seconds == 20 and len(api.sent) == 1


def test_a_long_retry_after_stops_at_once(api):
    api.replies = [bad(429, "Rate limit reached", headers={"retry-after": "432"})]
    assert stopped("daily").seconds == 432 and len(api.sent) == 1


def test_429_again_and_again(api):
    api.replies = [bad(429, "slow down", headers={"retry-after": "5"})] * 4
    assert stopped("busy").seconds == 300 and len(api.sent) == 4


@pytest.mark.parametrize("reply, kind", (
    (bad(401, "Invalid API Key", "invalid_api_key"), "key"), (bad(403, "Forbidden"), "key"),
    (bad(404, "The model does not exist", "model_not_found"), "model"),
    (bad(400, "The model has been decommissioned", "model_decommissioned"), "model"),
    (bad(403, "The model is blocked", "model_permission_blocked_org"), "model")))
def test_wrong_key_or_model(api, reply, kind):
    api.replies = [reply]
    stopped(kind)
    assert len(api.sent) == 1


def test_a_key_that_cannot_be_sent(api):
    api.replies = [UnicodeEncodeError("ascii", KEY + "…", 19, 20, "ordinal not in range")]
    stopped("key")


def test_server_errors(api):
    api.replies = [bad(500), httpx.Response(503, text="<html>Service Unavailable</html>")]
    assert ask() == {"a": 1} and [b - a for a, b in zip(api.at, api.at[1:])] == [10, 20]
    api.replies = [bad(502)] * 4
    stopped("busy")


def test_no_connection_and_timeouts(api):
    api.replies = [httpx.ConnectError(f"failed {KEY}"), httpx.ReadTimeout("slow")]
    assert ask() == {"a": 1}
    used = calls()
    assert len(used) == 2 and used[0][1] > 2000 and used[1][1] == 500  # Groq had the slow one, and may have counted it
    api.replies = [httpx.ConnectTimeout("slow")] * 4
    assert stopped("busy").detail == "ConnectTimeout"


@pytest.mark.parametrize("reply", (
    good("not json"), good("null"), good("[1]"), good(None), httpx.Response(200, text="<html>"), httpx.Response(200, json=None),
    httpx.Response(200, json={}), httpx.Response(200, json={"choices": []}), httpx.Response(200, json={"choices": [None]}),
    httpx.Response(200, json={"choices": [{"message": None}], "usage": None})))
def test_unusable_answers(api, reply):
    api.replies = [reply]
    assert refused() == "the answer was not in the expected form"
    assert len(api.sent) == 1 and calls()[0][1] >= 500  # unknown use is counted in full


def test_cut_off_answer(api):
    api.replies = [good('{"a": ', finish="length")]
    assert refused() == "the answer was cut off"


def test_requests_groq_refuses(api):
    api.replies = [bad(400, "Generated JSON does not match the expected schema.", "json_validate_failed"), bad(413, "Request too large")]
    assert "HTTP 400" in refused() and "HTTP 413" in refused() and len(api.sent) == 2


def test_an_oversized_request_is_never_sent(api):
    assert "over the limit per minute" in refused(text="x" * 30000)
    refused(max_tokens=8000)
    assert not api.sent and not calls() and groq.note() is None


def test_the_past_24_hours_count(api):
    db.q("INSERT INTO groq_calls (purpose, tokens, at) VALUES ('weekly', 60000, now()), ('daily', 90000, now() - interval '25 hours')")
    assert groq.room("daily") == (140000, 99)
    db.q("INSERT INTO groq_calls (purpose, tokens) VALUES ('daily', 139000)")
    assert stopped("daily").seconds == 900 and not api.sent
    db.q("DELETE FROM groq_calls")
    db.q("INSERT INTO groq_calls (purpose) SELECT 'daily' FROM generate_series(1, 100)")
    assert groq.room("daily") == (200000, 0)
    stopped("daily")
    assert not api.sent


@pytest.mark.parametrize("day", (SUNDAY, MONDAY))
def test_room_is_kept_for_the_weekly_report(api, monkeypatch, day):
    set_day(monkeypatch, day)
    assert groq.room("daily") == (160000, 88) and groq.room("weekly") == (200000, 100)
    db.q("INSERT INTO groq_calls (purpose, tokens) VALUES ('daily', 159000)")
    stopped("daily")
    assert not api.sent and ask("weekly") == {"a": 1}
    week = "INSERT INTO weekly (start, finish, state, requested_at) VALUES (%s, %s, %s, '2026-12-21 12:00+00') ON CONFLICT (start) DO UPDATE SET state = excluded.state"
    db.q(week, (dt.date(2026, 12, 7), dt.date(2026, 12, 13), "done"))  # another week changes nothing
    for state, kept in (("writing", 40000), ("waiting", 40000), ("done", 0), ("failed", 0)):
        db.q(week, (dt.date(2026, 12, 14), SUNDAY, state))
        assert groq.room("daily")[0] == 200000 - 159000 - 500 - kept, state
    db.q("UPDATE weekly SET requested_at = '2026-12-20 12:00+00'")  # made by hand on Sunday: Monday's report is still to come
    assert groq.room("daily")[0] == 200000 - 159000 - 500 - 40000


def test_nothing_is_kept_on_other_days(api, monkeypatch):
    for n in range(1, 6):
        set_day(monkeypatch, MONDAY + dt.timedelta(days=n))
        assert groq.room("daily") == (200000, 100)


def test_note_goes_away(api, monkeypatch):
    api.replies = [bad(401)]
    stopped("key")
    ask()
    assert groq.note() is None
    api.replies = [bad(401)]
    stopped("key")
    monkeypatch.setattr(config, "GROQ_API_KEY", "")  # turned off: nothing to explain
    assert groq.note() is None and not groq.enabled()
    monkeypatch.setattr(config, "GROQ_API_KEY", KEY)
    db.save_setting("groq_note", "something else")
    assert groq.note() is None


def test_an_outage_does_not_use_up_the_day(api):
    api.replies = [bad(503)] * 8
    stopped("busy")
    stopped("busy")
    assert len(api.sent) == 8 and calls() == [] and groq.room("daily")[1] == 100


def test_a_model_without_strict_answers(api):
    """A wrong setting, which must be said on the dashboard instead of costing every story its tries."""
    api.replies = [bad(400, "This model does not support response format `json_schema`.", "invalid_request_error")]
    stopped("model")
    assert "GROQ_MODEL" in groq.note()["text"] and len(api.sent) == 1
