"""Polite, guarded HTTP: robots.txt, per-host delay, size limit, and no private addresses."""
import ipaddress
import os
import re
import socket
import threading
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from protego import Protego

from . import config

MAX_BYTES = 6_000_000
_TRACKING = re.compile(r"^(utm_|fbclid|gclid|spm|from$|ref$|src$|isappinstalled)", re.I)
_BEHIND_PROXY = bool(os.getenv("HTTPS_PROXY") or os.getenv("https_proxy"))


class FetchError(Exception):
    pass


class Disallowed(FetchError):
    pass


def clean_url(url):
    """One spelling per page: no fragment, tracking parameters, default port or upper-case host."""
    p = urlsplit(url.strip())
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        raise FetchError("Only http and https addresses can be used")
    host = p.hostname.lower()
    if p.port and p.port not in (80, 443):
        host += f":{p.port}"
    query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)])
    return urlunsplit((p.scheme.lower(), host, p.path or "/", query, ""))


def dedupe_key(url):
    """http and https versions of a page count as the same page."""
    return re.sub(r"^http://", "https://", clean_url(url))


def assert_public(url):
    """Refuse addresses inside the server's own network (the checker accepts any typed address)."""
    p = urlsplit(url)
    if p.port not in (None, 80, 443):
        raise FetchError("Only the standard web ports are allowed")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        if _BEHIND_PROXY and not re.fullmatch(r"[\d.:a-fA-F]+|localhost|[^.]+", p.hostname or ""):
            return  # the proxy resolves names; bare names and literal addresses are still refused
        raise FetchError(f"The address {p.hostname} could not be found")
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise FetchError("That address points inside a private network")


class Page:
    def __init__(self, url, status, content, content_type):
        self.url, self.status, self.content, self.content_type = url, status, content, content_type


class Fetcher:
    def __init__(self):
        self.client = httpx.Client(timeout=httpx.Timeout(30, connect=15), follow_redirects=False,
                                   headers={"User-Agent": config.USER_AGENT,
                                            "Accept-Language": "en,zh-CN;q=0.9,zh;q=0.8"})
        self._robots, self._last, self._lock = {}, {}, threading.Lock()

    def close(self):
        self.client.close()

    def _wait(self, host, delay):
        with self._lock:
            due = max(self._last.get(host, 0) + delay, time.monotonic())
            self._last[host] = due
        time.sleep(max(0, due - time.monotonic()))

    def _request(self, url, check_robots):
        for _ in range(6):
            assert_public(url)
            delay = config.REQUEST_DELAY
            if check_robots:
                rules = self.robots(url)
                if not rules["parser"].can_fetch(url, config.USER_AGENT_TOKEN):
                    raise Disallowed("robots.txt does not allow this page")
                delay = min(max(delay, rules["parser"].crawl_delay(config.USER_AGENT_TOKEN) or 0), 30)
            self._wait(urlsplit(url).hostname, delay)
            try:
                with self.client.stream("GET", url) as r:
                    if r.is_redirect:
                        url = urljoin(url, r.headers.get("location", ""))
                        continue
                    body = b""
                    for chunk in r.iter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise FetchError("The page is too large")
                    return Page(url, r.status_code, body, r.headers.get("content-type", ""))
            except httpx.HTTPError as e:
                raise FetchError(f"{type(e).__name__}: {e}"[:300])
        raise FetchError("Too many redirects")

    def robots(self, url):
        """Missing robots.txt means allowed; an unreachable one means not allowed (RFC 9309)."""
        p = urlsplit(url)
        root = f"{p.scheme}://{p.netloc}"
        if root not in self._robots:
            try:
                page = self._request(root + "/robots.txt", check_robots=False)
            except FetchError as e:
                raise FetchError(f"robots.txt could not be read ({e})")
            if page.status >= 500 or page.status == 429:
                raise FetchError(f"robots.txt could not be read (HTTP {page.status})")
            text = page.content.decode("utf-8", "replace") if page.status == 200 else ""
            if "<html" in text[:2000].lower():
                text = ""
            self._robots[root] = {"text": text, "parser": Protego.parse(text)}
        return self._robots[root]

    def get(self, url, browser=False):
        if browser:
            return self._browser_get(url)
        page = self._request(url, check_robots=True)
        if page.status != 200:
            raise FetchError(f"HTTP {page.status}")
        return page

    def _browser_get(self, url):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            raise FetchError("This site needs a browser, which is not installed (see INSTALL_BROWSER)")
        assert_public(url)
        rules = self.robots(url)
        if not rules["parser"].can_fetch(url, config.USER_AGENT_TOKEN):
            raise Disallowed("robots.txt does not allow this page")
        self._wait(urlsplit(url).hostname, config.REQUEST_DELAY)

        def guard(route):
            try:
                if route.request.resource_type in ("image", "media", "font"):
                    return route.abort()
                assert_public(route.request.url)
                route.continue_()
            except FetchError:
                route.abort()

        with sync_playwright() as pw:
            try:
                b = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH") or None)
            except Error:
                raise FetchError("This site needs a browser, which is not installed (see INSTALL_BROWSER)")
            try:
                tab = b.new_page(user_agent=config.USER_AGENT)
                tab.route("**/*", guard)
                r = tab.goto(url, wait_until="domcontentloaded", timeout=45_000)
                tab.wait_for_timeout(3000)
                if not r or r.status != 200:
                    raise FetchError(f"HTTP {r.status if r else 'no response'}")
                return Page(tab.url, 200, tab.content().encode(), "text/html; charset=utf-8")
            except Error as e:
                raise FetchError(f"Browser: {str(e)[:200]}")
            finally:
                b.close()
