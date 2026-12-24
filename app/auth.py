"""Signing in: one username, one password. Sessions and failed attempts are kept in the database."""
import hashlib
import hmac
import ipaddress
import os
import secrets

import itsdangerous

from . import config, db

HOURS = 12                 # a session ends this long after signing in, used or not
MINUTES = 15               # failed attempts count for this long
PER_ADDRESS, OVERALL = 8, 100
DEVICE = "device"          # cookie of a browser that has signed in before
DEVICE_AGE = 180 * 86400


def check():
    """Stop with one clear message when a setting is missing or too short. Never shows a value."""
    wrong = [text for bad, text in (
        (not config.DASHBOARD_USERNAME, "DASHBOARD_USERNAME (the name you sign in with)"),
        (len(config.DASHBOARD_PASSWORD) < 14, "DASHBOARD_PASSWORD (14 or more characters)"),
        (len(config.SECRET_KEY) < 32, "SECRET_KEY (32 or more characters)")) if bad]
    if wrong:
        raise SystemExit(f"The dashboard cannot start. Missing or too short: {', '.join(wrong)}.\n"
                         "Set this in the .env file, or under Variables on Railway, then start it again.")


def _keyed(text):
    return hmac.new(config.SECRET_KEY.encode(), text.encode("utf-8", "replace"), hashlib.sha256).hexdigest()


def account():
    """Changes with the username or password. Useless to anyone who has the database but not SECRET_KEY."""
    return _keyed(f"account\0{config.DASHBOARD_USERNAME}\0{config.DASHBOARD_PASSWORD}")


def right(username, password):
    """Both are always compared, as hashes of equal length, so the time taken says nothing about either."""
    name = hmac.compare_digest(_keyed(username.strip()), _keyed(config.DASHBOARD_USERNAME))
    word = hmac.compare_digest(_keyed(password), _keyed(config.DASHBOARD_PASSWORD))
    return name & word


# ---- failed attempts ----
def address(request):
    """The visitor's address. Behind Caddy, uvicorn reads it from X-Forwarded-For, where Caddy replaces whatever the
    visitor sent. Railway says to use X-Real-IP, which its edge sets; Caddy passes that one on unchecked, so it counts
    on Railway only."""
    host = request.client.host if request.client else ""
    if os.getenv("RAILWAY_ENVIRONMENT_ID"):
        host = request.headers.get("x-real-ip") or host
    try:
        ip = ipaddress.ip_address(host.strip())
    except ValueError:
        return "unknown"
    ip = getattr(ip, "ipv4_mapped", None) or ip
    # One IPv6 customer has a whole /64 to choose from
    return str(ip) if ip.version == 4 else str(ipaddress.ip_network((int(ip), 64), strict=False))


def _signer():
    return itsdangerous.TimestampSigner(config.SECRET_KEY, salt=f"device:{account()}")


def device(request):
    """The number of a browser that signed in before, or None."""
    try:
        return _signer().unsign(request.cookies.get(DEVICE, ""), max_age=DEVICE_AGE).decode()
    except itsdangerous.BadSignature:
        return None


def device_cookie(request):
    return _signer().sign(device(request) or secrets.token_hex(16)).decode()


def who(request):
    """Whom an attempt is counted against. A browser that signed in before has its own count, so strangers who use up
    the limit of an address, or the overall one, cannot keep the owner out."""
    d = device(request)
    return f"device:{d}" if d else address(request)


def attempt(key):
    """Record an attempt before the password is looked at, and say whether it may go ahead. One at a time, so
    many requests sent together cannot slip past the limit. Refused attempts are not recorded: the wait never grows."""
    with db.pool.connection() as c, c.transaction():
        c.execute("SELECT pg_advisory_xact_lock(7003)")  # 7001 is taken by db.init, and 7002 by the worker for as long as it runs
        c.execute("DELETE FROM failed_logins WHERE at < now() - make_interval(mins => %s)", (MINUTES,))
        n = c.execute("SELECT count(*) AS everyone, count(*) FILTER (WHERE ip = %s) AS own FROM failed_logins", (key,)).fetchone()
        if n["own"] >= PER_ADDRESS or (n["everyone"] >= OVERALL and not key.startswith("device:")):
            return False
        c.execute("INSERT INTO failed_logins (ip) VALUES (%s)", (key,))
        return True


def forgive(key):
    db.q("DELETE FROM failed_logins WHERE ip = %s", (key,))


# ---- sessions ----
def _id(token):
    return hashlib.sha256(str(token).encode("utf-8", "replace")).hexdigest()


def start():
    """A new session. Returns the token for the cookie; the database keeps only its hash."""
    token = secrets.token_urlsafe(32)
    db.q("DELETE FROM sessions WHERE expires_at <= now() OR account <> %s", (account(),))
    db.q("INSERT INTO sessions (id, csrf, account, expires_at) VALUES (%s, %s, %s, now() + make_interval(hours => %s))",
         (_id(token), secrets.token_urlsafe(24), account(), HOURS))
    return token


def find(token):
    return token and db.one("SELECT csrf FROM sessions WHERE id = %s AND account = %s AND expires_at > now()", (_id(token), account()))


def end(token):
    if token:
        db.q("DELETE FROM sessions WHERE id = %s", (_id(token),))
