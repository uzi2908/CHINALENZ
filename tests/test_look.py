"""The light and dark switch."""
import re

import pytest
from fastapi.testclient import TestClient
from test_core import close_pool, fresh  # noqa: F401  (fixtures)

from app import web

DEVICE = 'media="(prefers-color-scheme:dark)"'


@pytest.fixture()
def site(fresh):  # noqa: F811
    with TestClient(web.app) as c:
        c.post("/login", data={"username": "tester", "password": "test-password-1"})
        c.token = re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)
        yield c


def state(c, path="/"):
    html = c.get(path).text
    return "dark.css" in html, DEVICE in html, re.search(r'aria-pressed="true">([^<]+)', html).group(1)


def test_choice_is_kept(site):
    assert state(site) == (True, True, "Same as device")
    choose = lambda look: site.post("/look", data={"csrf": site.token, "look": look})
    choose("dark")
    assert state(site) == state(site, "/keywords") == (True, False, "Dark")
    choose("light")
    assert state(site) == (False, False, "Light")
    choose("nonsense")
    assert state(site) == (True, True, "Same as device")
    choose("dark")
    site.post("/logout", data={"csrf": site.token})
    page = site.get("/login").text  # the sign-in page has no switch, but keeps the choice
    assert "dark.css" in page and DEVICE not in page and 'id="look"' not in page


def test_returns_to_the_same_page(site):
    page = site.get("/keywords?text=navy&state=all").text
    here = re.search(r'name="back" value="([^"]*)"><button name="look"', page).group(1).replace("&amp;", "&")
    go = lambda back: site.post("/look", data={"csrf": site.token, "look": "dark", "back": back}, follow_redirects=False).headers["location"]
    assert go(here) == "/keywords?text=navy&state=all"
    for evil in ("https://evil.example", "//evil.example", "/\\evil.example", "/\t/evil.example", "/x\r\nSet-Cookie: a=b", ""):
        assert go(evil) == "/"
