"""Background process: the daily run, 'run now' requests, site checks, translation and AI steps."""
import datetime as dt
import logging
import threading
import time

import psycopg

from . import collect, config, db, groq, model, sitecheck, summary, telegram, translate, weekly

log = logging.getLogger("worker")


def collector():
    """Queue the daily run when it is due, and carry out queued runs one at a time."""
    h, m = map(int, config.RUN_AT.split(":"))
    while True:
        try:
            now = dt.datetime.now(config.TIMEZONE)
            due = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if due <= now < due + dt.timedelta(hours=6) and not db.one(
                    "SELECT 1 FROM runs WHERE trigger = 'schedule' AND requested_at >= %s", (due,)):
                db.q("INSERT INTO runs (trigger) VALUES ('schedule')")
            r = db.one("SELECT id FROM runs WHERE state = 'queued' ORDER BY id LIMIT 1")
            if r:
                collect.run(r["id"])
        except Exception:
            log.exception("collector")
        time.sleep(5)


def checker():
    """Test newly added sites at once, and re-test them weekly."""
    while True:
        try:
            r = db.one("""UPDATE sources SET check_status = 'checking' WHERE id = (
                            SELECT id FROM sources WHERE check_status = 'unchecked' ORDER BY id LIMIT 1) RETURNING id""")
            r = r or db.one("""SELECT id FROM sources WHERE method IS DISTINCT FROM 'gdelt' AND NOT paused
                               AND check_status <> 'not_allowed' AND checked_at < now() - interval '7 days'
                               ORDER BY checked_at LIMIT 1""")
            if r:
                sitecheck.run_check(r["id"])
                continue
            # Once every site has been checked, collect at once instead of waiting for the daily run
            db.q("""INSERT INTO runs (trigger) SELECT 'first' WHERE NOT EXISTS (
                      SELECT 1 FROM runs WHERE trigger = 'first' OR stats <> '{}' OR state IN ('queued', 'running'))""")
        except Exception:
            log.exception("checker")
        time.sleep(3)


def classifier():
    while True:
        wait = 20
        try:
            model.step()
        except Exception as e:
            log.error("AI step: %s", e)
            wait = 300
        time.sleep(wait)


def translating():
    while True:
        wait = 10
        try:
            if translate.available() and translate.step():
                continue
        except Exception:
            log.exception("translation")
            wait = 60
        translate.unload()
        time.sleep(wait)


def writing():
    """The weekly report and the daily summary, one after the other, because they share Groq's limits."""
    while True:
        wait = 30
        try:
            if groq.enabled() and (weekly.step() or summary.step()):
                continue
        except groq.Unavailable as e:  # already explained on the dashboard
            log.warning("Groq: %s", e.detail)
            wait = min(max(e.seconds, 60), 900)
        except Exception:
            log.exception("summaries")
            wait = 300
        time.sleep(wait)


def messaging():
    """Telegram: new chats, the daily summary and the weekly report. Does nothing without a token."""
    while True:
        wait = 5
        try:
            telegram.step()
        except Exception:
            log.exception("Telegram")
            wait = 300
        time.sleep(wait)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("fontTools").setLevel(logging.WARNING)  # many lines for each PDF
    db.pool.open(wait=True, timeout=60)
    db.init()
    # During an update the old and new versions overlap for a moment: only one may work at a time
    lock = psycopg.connect(config.DATABASE_URL, autocommit=True)
    while not lock.execute("SELECT pg_try_advisory_lock(7002)").fetchone()[0]:
        time.sleep(3)
    # Work cut off by a restart is picked up again
    db.q("UPDATE runs SET state = 'failed', finished_at = now(), error = 'Interrupted by a restart' WHERE state = 'running'")
    db.q("UPDATE sources SET check_status = 'unchecked' WHERE check_status = 'checking'")
    if not model.enabled():
        log.warning("No ANTHROPIC_API_KEY: stories are sorted by keywords only, without summaries")
    if not groq.enabled():
        log.warning("No GROQ_API_KEY: no daily summary and no weekly report")
    if not telegram.enabled():
        log.warning("No TELEGRAM_BOT_TOKEN: nothing is sent to Telegram")
    if not translate.available():
        log.warning("Translation is off, or its model is missing from %s: Chinese text is shown in Chinese", config.TRANSLATION_MODEL_DIR)
    threads = [threading.Thread(target=t, daemon=True, name=t.__name__) for t in (collector, checker, classifier, translating, writing, messaging)]
    for t in threads:
        t.start()
    while all(t.is_alive() for t in threads):
        lock.execute("SELECT 1")  # ends the process, and so restarts it, if the lock is lost
        time.sleep(5)


if __name__ == "__main__":
    main()
