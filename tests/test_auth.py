"""Signing in: credentials, sessions, the limit on failed attempts, and pages that must stay closed."""
import inspect
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from starlette.routing import Mount
from test_core import close_pool, fresh  # noqa: F401  (fixtures)

from app import auth, config, db, web

GOOD = {"username": "tester", "password": "test-password-1"}
WRONG = "That username or password is not right."
OPEN = {"/login", "/health"}


@pytest.fixture()
def site(fresh):  # noqa: F811
    with TestClient(web.app):  # opens the database
        yield lambda ip="203.0.113.1": TestClient(web.app, client=(ip, 1), follow_redirects=False)


def signed_in(c):
    r = c.get("/runs")
    assert r.status_code == 200 or r.headers["location"] == "/login"
    return r.status_code == 200


def fails(c, **form):
    return c.post("/login", data={**GOOD, "password": "nope", **form}).status_code


def count(table):
    return db.one(f"SELECT count(*) AS n FROM {table}")["n"]


def test_every_page_needs_sign_in(site):
    c, seen = site(), set()
    for route in web.app.routes:
        if isinstance(route, Mount):
            assert route.path == "/static"
            continue
        assert isinstance(route, APIRoute), route  # a new kind of route needs its own check here
        seen.add(route.path)
        if route.path in OPEN:
            continue
        for method in route.methods:
            r = c.request(method, re.sub(r"\{[^}]*\}", "1", route.path))
            assert r.status_code == 303 and r.headers["location"] == "/login", (method, route.path)
    assert OPEN | {"/", "/runs", "/keywords"} <= seen
    assert c.get("/health").status_code == 200 and c.get("/static/style.css").status_code == 200


def test_every_form_needs_its_token(site):
    c = site()
    c.post("/login", data=GOOD)
    for route in web.app.routes:
        if isinstance(route, APIRoute) and "POST" in route.methods and route.path != "/login":
            for data in ({}, {"csrf": "bad"}):
                assert c.post(re.sub(r"\{[^}]*\}", "1", route.path), data=data).status_code == 403, route.path
    assert signed_in(c)


def test_wrong_username_and_wrong_password_look_the_same(site):
    c = site()
    pages = [c.post("/login", data={**GOOD, **x}) for x in ({"username": "other"}, {"password": "nope"}, {"username": "x", "password": "y"},
                                                            {"username": "é\0", "password": "密码"})]
    pages.append(c.post("/login"))
    assert {r.status_code for r in pages} == {401} and len({r.text for r in pages}) == 1 and WRONG in pages[0].text
    assert not signed_in(c) and count("sessions") == 0
    page = c.get("/login").text
    assert 'autocomplete="username"' in page and 'autocomplete="current-password"' in page
    assert c.post("/login", data={**GOOD, "username": " tester "}).status_code == 303  # phones add a space


def test_both_are_always_compared(monkeypatch):
    calls, real = [], auth.hmac.compare_digest
    monkeypatch.setattr(auth.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    assert auth.right("tester", "test-password-1") and not auth.right("x", "y") and not auth.right("x", "test-password-1")
    assert len(calls) == 6


def test_long_input_is_harmless(site):
    c = site()
    assert fails(c, username="a" * 5000, password="b" * 5000) == 401
    assert fails(c, password="b" * 2_000_000) == 413
    assert c.post("/login", data=GOOD).status_code == 303


def test_session_ends(site):
    c, copy = site(), site()
    r = c.post("/login", data=GOOD)
    cookie = next(x for x in r.headers.get_list("set-cookie") if x.startswith("session="))
    assert "httponly" in cookie and "samesite=lax" in cookie and "Max-Age=43200;" in cookie
    row = db.one("SELECT *, extract(epoch FROM expires_at - created_at) AS seconds FROM sessions")
    assert round(row["seconds"]) == 12 * 3600
    page = c.get("/runs")
    assert page.headers["cache-control"] == "no-store"
    # Signing out ends copies of the cookie too
    copy.cookies.set("session", c.cookies["session"])
    assert signed_in(copy)
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    assert c.post("/logout", data={"csrf": token}).headers["location"] == "/login"
    assert count("sessions") == 0 and not signed_in(copy) and not signed_in(c)
    # Use does not make a session last longer, and old rows are removed at the next sign-in
    c.post("/login", data=GOOD)
    db.q("UPDATE sessions SET expires_at = now()")
    assert not signed_in(c)
    site().post("/login", data=GOOD)
    assert count("sessions") == 1


def test_each_sign_in_gets_a_new_token(site):
    c, copy = site(), site()
    c.post("/login", data=GOOD)
    first = db.one("SELECT id, csrf FROM sessions")
    copy.cookies.set("session", c.cookies["session"])
    c.post("/login", data=GOOD)
    second = db.one("SELECT id, csrf FROM sessions")  # the earlier one is gone
    assert first["id"] != second["id"] and first["csrf"] != second["csrf"]
    assert signed_in(c) and not signed_in(copy)


@pytest.mark.parametrize("name", ["DASHBOARD_USERNAME", "DASHBOARD_PASSWORD"])
def test_changed_credentials_end_every_session(site, monkeypatch, name):
    c = site()
    c.post("/login", data=GOOD)
    assert signed_in(c)
    monkeypatch.setattr(config, name, "something-else-2")
    assert not signed_in(c)


def test_messages_still_work(site):
    c = site()
    c.post("/login", data=GOOD)
    token = re.search(r'name="csrf" value="([^"]+)"', c.get("/keywords").text).group(1)
    r = c.post("/keywords", data={"csrf": token, "en": "pla", "category": "military"})
    assert 'class="flash"' in c.get(r.headers["location"]).text
    assert 'class="flash"' not in c.get("/keywords").text


def test_limit_per_address(site):
    a, b = site(), site("203.0.113.2")
    assert fails(b) == 401
    assert [fails(a) for _ in range(9)] == [401] * 8 + [429]
    assert site().post("/login", data=GOOD).status_code == 429  # the right password does not help, nor does dropping cookies
    assert count("failed_logins") == 9  # refused attempts do not make the wait longer
    assert b.post("/login", data=GOOD).status_code == 303
    assert count("failed_logins") == 8  # success clears only its own address
    db.q("UPDATE failed_logins SET at = now() - interval '16 minutes'")
    assert a.post("/login", data=GOOD).status_code == 303
    assert count("failed_logins") == 0


def test_parallel_attempts_do_not_pass_the_limit(site):
    c = site()
    with ThreadPoolExecutor(20) as many:
        codes = list(many.map(lambda _: fails(c), range(40)))
    assert codes.count(401) == 8 and codes.count(429) == 32


def test_strangers_cannot_keep_the_owner_out(site):
    owner = site()
    owner.post("/login", data=GOOD)
    owner.cookies.delete("session")
    db.q("INSERT INTO failed_logins (ip) SELECT 'x' || n FROM generate_series(1, 92) n")
    stranger = site()  # at the owner's own address
    assert [fails(stranger) for _ in range(8)] == [401] * 8
    assert fails(stranger) == 429 and fails(site("203.0.113.9")) == 429  # the address, and the overall limit
    assert [fails(owner) for _ in range(2)] == [401] * 2
    assert owner.post("/login", data=GOOD).status_code == 303
    # A browser that signed in before has a limit as well, and a made-up cookie gives nothing
    assert [fails(owner) for _ in range(9)] == [401] * 8 + [429]
    forged = site("203.0.113.9")
    forged.cookies.set(auth.DEVICE, "0123.abc.def")
    assert fails(forged) == 429


def test_address(monkeypatch):
    def ip(host, **headers):
        return auth.address(SimpleNamespace(client=SimpleNamespace(host=host), headers=Headers(headers)))
    monkeypatch.delenv("RAILWAY_ENVIRONMENT_ID", raising=False)
    assert ip("1.2.3.4") == ip("::ffff:1.2.3.4") == "1.2.3.4"
    assert ip("2001:db8:1:2:3::4") == ip("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64" != ip("2001:db8:1:3::4")
    assert ip("made up") == ip("z" * 9000) == "unknown"
    assert ip("1.2.3.4", **{"x-real-ip": "9.9.9.9"}) == "1.2.3.4"  # a visitor can send this through Caddy
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "e")
    assert ip("1.2.3.4", **{"x-real-ip": "9.9.9.9"}) == "9.9.9.9" and ip("1.2.3.4") == "1.2.3.4"


@pytest.mark.parametrize("change, named", [
    ({"DASHBOARD_USERNAME": " "}, ["DASHBOARD_USERNAME"]),
    ({"DASHBOARD_PASSWORD": "thirteen-char"}, ["DASHBOARD_PASSWORD"]),
    ({"SECRET_KEY": "s" * 31}, ["SECRET_KEY"]),
    ({"DASHBOARD_USERNAME": "", "DASHBOARD_PASSWORD": "", "SECRET_KEY": ""}, ["DASHBOARD_USERNAME", "DASHBOARD_PASSWORD", "SECRET_KEY"])])
def test_does_not_start_without_settings(change, named):
    env = {**os.environ, "DASHBOARD_USERNAME": "tester", "DASHBOARD_PASSWORD": "p" * 14, "SECRET_KEY": "s" * 32, **change}
    r = subprocess.run([sys.executable, "-c", "from app import auth; auth.check()"], env=env, cwd=web.HERE.parent, capture_output=True, text=True)
    assert r.returncode == 1 and "Traceback" not in r.stderr and ".env" in r.stderr and "Railway" in r.stderr
    assert [n for n in ("DASHBOARD_USERNAME", "DASHBOARD_PASSWORD", "SECRET_KEY") if n in r.stderr] == named
    assert not any(v.strip() and v in r.stderr for v in change.values())


def test_sign_in_while_the_worker_runs(fresh):  # noqa: F811
    """The worker holds its lock for as long as it runs. Signing in must not wait for it."""
    import threading

    import psycopg
    from app import worker
    number = re.search(r"pg_try_advisory_lock\((\d+)\)", inspect.getsource(worker)).group(1)
    with TestClient(web.app) as c, psycopg.connect(config.DATABASE_URL, autocommit=True) as held:
        held.execute(f"SELECT pg_advisory_lock({number})")
        got = []
        t = threading.Thread(daemon=True, target=lambda: got.append(
            c.post("/login", data={"username": "tester", "password": "test-password-1"}, follow_redirects=False).headers["location"]))
        t.start()
        t.join(15)
        stuck = t.is_alive()
        held.execute(f"SELECT pg_advisory_unlock({number})")  # lets a waiting sign-in finish, so the test fails instead of hanging
        t.join(15)
        assert not stuck and got == ["/"]
