"""Settings, all read from environment variables (see .env.example)."""
import os
import pathlib
from zoneinfo import ZoneInfo


def _bool(name, default=False):
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://osint:osint@localhost:5432/osint")
DASHBOARD_USERNAME = os.getenv("DASHBOARD_USERNAME", "").strip()
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
SECRET_KEY = os.getenv("SECRET_KEY", "")
COOKIE_SECURE = _bool("COOKIE_SECURE", True)

TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "UTC"))
RUN_AT = os.getenv("RUN_AT", "05:00")            # local time of the daily run
# Starting values of the two limits on the Runs page. Once changed there, the dashboard's choice is used
MAX_AGE_DAYS = int(os.getenv("MAX_AGE_DAYS", "7"))
MAX_NEW_PER_SOURCE = int(os.getenv("MAX_NEW_PER_SOURCE", "80"))
LAST_RUN = "last_run"
AGE_CHOICES = {str(MAX_AGE_DAYS): f"The past {MAX_AGE_DAYS} days", LAST_RUN: "Since the last run", "1": "The past day",
               **{str(d): f"The past {d} days" for d in (2, 3, 7, 14, 30)}}
PER_SOURCE_CHOICES = sorted({25, 50, 80, 150, MAX_NEW_PER_SOURCE})
GDELT_HOURS = int(os.getenv("GDELT_HOURS", "24"))          # how far back the first GDELT read goes; 0 = off
GDELT_MAX_PAGES = int(os.getenv("GDELT_MAX_PAGES", "150"))  # pages opened per run from GDELT links
RSSHUB_URL = os.getenv("RSSHUB_URL", "").strip().rstrip("/")  # your own RSSHub, empty when there is none
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "2"))
BOT_NAME = "DefenceMonitorBot"
CONTACT = os.getenv("CONTACT_URL", "").strip()   # optional, sent to every site visited
USER_AGENT_TOKEN = BOT_NAME
USER_AGENT = f"Mozilla/5.0 (compatible; {BOT_NAME}/1.0{'; +' + CONTACT if CONTACT else ''})"

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
MODEL = os.getenv("MODEL", "claude-haiku-5-5")
MODEL_MODE = os.getenv("MODEL_MODE", "batch")    # batch (half price) or direct
MAX_MODEL_CHARS = 24_000

# Daily and weekly summaries, written by Groq. Off without a key. The limits are those of your Groq account:
# see console.groq.com/settings/limits
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-120b"
GROQ_RPM = int(os.getenv("GROQ_RPM", "10"))              # requests per minute
GROQ_RPD = int(os.getenv("GROQ_RPD", "100"))             # requests per day
GROQ_TPM = int(os.getenv("GROQ_TPM", "8000"))            # tokens per minute
GROQ_TPD = int(os.getenv("GROQ_TPD", "200000"))          # tokens per day
GROQ_WEEKLY_TOKENS = int(os.getenv("GROQ_WEEKLY_TOKENS", "40000"))  # kept free for the weekly report on Sundays and Mondays
GROQ_NEXT_DAY_TOKENS = int(os.getenv("GROQ_NEXT_DAY_TOKENS", "80000"))  # stories from earlier days leave this much for the next daily summary
GROQ_WEEKLY_REQUESTS = int(os.getenv("GROQ_WEEKLY_REQUESTS", "12"))

# Sends the daily summary and the weekly report to Telegram. Off without a token. The Runs page shows how to connect a chat
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

# Offline translation of Chinese text. The model is put in place when the Docker image is built (models/get.py)
TRANSLATE = _bool("TRANSLATE", True)
TRANSLATE_THREADS = int(os.getenv("TRANSLATE_THREADS", "2"))
TRANSLATION_MODEL_DIR = os.getenv("TRANSLATION_MODEL_DIR", str(pathlib.Path(__file__).resolve().parent.parent / "models"))
MAX_TRANSLATE_CHARS = 20_000

# The categories of a new database. After that the "categories" table counts, and db.load_categories() replaces the two
# dicts below with new ones. So read config.CATEGORIES at the moment of use and never copy it at import
STARTER_CATEGORIES = {
    "political": "Political",
    "military": "Military",
    "diplomatic": "Diplomatic",
    "economic": "Economic",
    "technological": "Technological",
    "infrastructure": "Infrastructure",
    "internal-security": "Internal Security",
    "energy-resources": "Energy & Resources",
}
CATEGORIES = dict(STARTER_CATEGORIES)
# Keywords may also be general context, which never makes an article a candidate by itself
GENERAL = {"general": "General China context"}
KEYWORD_CATEGORIES = {**CATEGORIES, **GENERAL}
STRENGTHS = {2: "Strong", 1: "Supporting", 0: "Context only"}
KINDS = {
    "state_media": "State media",
    "prc_government": "Chinese government",
    "foreign_government": "Foreign government",
    "think_tank": "Think tank",
    "press": "Independent press",
    "index": "Found through GDELT",
}
