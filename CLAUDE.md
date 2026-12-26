# ChinaLens

Context for Claude Code. State as of 26 December 2026. `README.md` has the full setup steps.

## Goal

The owner wants software that, every day, collects open-source news about China, limited to military and defence, and shows it formatted on a dashboard. In their terms:

- 600 to 700 keywords stored in the database and used for collection
- All Chinese state media, where it can be scraped
- A dashboard feature to add websites, with an automatic check that a site can be scraped
- News separated into PLA, diplomatic developments, military exercises and so on
- All websites kept in the database
- No duplicates shown

## Decisions already made

| Decision | Why |
| --- | --- |
| No Claude API or other paid AI for now | The owner said so. Everything must work with `ANTHROPIC_API_KEY` empty. An optional AI step exists in `app/model.py` and stays off without a key |
| Groq writes the daily summary and the weekly report (agreed on 24 December 2026) | The owner asked for them, and accepted that article text goes to Groq, an outside service. Everything else still works with `GROQ_API_KEY` empty |
| Summaries are specific and never force a connection | The owner wants plain English that is not vague. Points must cite their stories, and the connections section is left out when there are none |
| No "AI-written" label on the summaries | The owner's wish |
| Summaries start with TL;DR: 5 to 8 short numbered lines. The full summary follows, with numbered points and outlet names as links, on the Report page and in the PDFs. Nothing else is added | The owner found a paragraph too cluttered (24 December 2026). Numbers show how far one has read |
| Every message about Groq trouble ends with "Contact Ujjwal <3" and never shows a raw error | The owner's wish |
| The daily summary and the weekly report are sent to Telegram (26 December 2026) | The owner chose it over WhatsApp. Same words and PDFs as on the dashboard. Off without `TELEGRAM_BOT_TOKEN`. The text goes through Telegram, an outside service |
| A Telegram chat is connected with a private link on the Runs page that works once | Anyone can find a bot by its name. The bot does not answer chats that are not connected |
| Eight categories: Political, Military, Diplomatic, Economic, Technological, Infrastructure, Internal Security, Energy & Resources (26 December 2026) | The owner chose them, and the format of the summaries stayed the same. The owner also allowed new keywords, so that the newer sections get stories: pairs with origin `new sections` in `seed/keywords.csv`, and some suggested ones switched on. The scope is still China's military, defence and security, and the rule for keeping a story is the same |
| Categories are kept in the database and edited on the Categories page | The owner wants to add more. Removing one moves its keywords and stories to another; nothing is deleted |
| One username and one password, sessions of 12 hours, attempts and sessions in the database | Only the owner uses it. A restart does not reset the lockout, and signing out ends the session at once |
| Own computer first, Railway later | The owner asked for this order. Railway is easier for them than a rented server |
| Direct scraping, GDELT and RSSHub together | Scraping gives full text from chosen sites. GDELT finds links and still gives a headline when a site blocks us. RSSHub has ready-made readers for some Chinese sites. The owner asked for RSSHub to be included |
| GDELT's raw 15-minute files, not its search service or BigQuery | The search service refused most requests in testing. BigQuery needs a billing account. The files are free and need no account |
| Python, FastAPI, PostgreSQL, Docker Compose | One codebase for local use and Railway |
| Chinese is translated offline by OPUS-MT zh-en (the copy from the owner's ChinaLens 2.0), and always marked with a red dot, on the dashboard and in PDF files | The owner asked for a light, offline model that also runs on the deployed version. It needs no key. The owner asked for the dot instead of the words on 23 December 2026; the Usage window explains it, and so does one line at the top of each PDF that holds a translation |
| Design: "the lit eye" (24 December 2026). Dark ink headings with a dragon from Chen Rong's *Nine Dragons* (1244) on the Report and sign-in pages, a pale silk page, mineral blue and green. Eye gold only for the dragon's eyes, what is current, and the focus outline on dark ground. Magenta only for warnings, red only for the machine translation dot | Chosen by the owner, who found the earlier nautical chart look dull and does not want an AI-generated look. The theme is `app/static/theme.css`, loaded after `style.css`. Sources and licences are in `app/static/art/SOURCES.txt`; the originals and rejected options are in `design/`, which stays on the owner's computer and is not in git. Avoid gradients, shadows, rounded cards, emoji, all-caps labels, strings of middle dots, and scripts or files from other sites |
| Age limit chosen on the Runs page: past 7 days by default, or since the last run | The owner wants to control it from the dashboard. Stored in the `settings` table; `MAX_AGE_DAYS` is only the starting value |
| No fixed limit on keywords | The owner wants to add many more than 700. If a limit is ever needed, make it a setting on the dashboard |
| Sites that pass the check start by themselves | Starting each one by hand led to empty runs and confused the owner |

### Decisions to review

The owner wants to look at these again later.

- **Articles without a date are skipped** (decided 22 December 2026). Reason: they could be years old. To review: compare the "Undated" column on the Runs page with "New". To undo: change `out_of_range` in `app/collect.py`, and run `DELETE FROM links WHERE outcome = 'undated'` so that skipped links are tried again. One exception: when GDELT finds a page that will not open, its headline is kept with the day GDELT saw it.

The owner asked to discuss the approach before building. Agree on any change to these decisions with them first.

## Code layout

| File | Purpose |
| --- | --- |
| `app/config.py` | Settings from environment variables, and the starter categories. `db.load_categories()` replaces `config.CATEGORIES` and `config.KEYWORD_CATEGORIES`, so read them at the moment of use and never copy them at import |
| `app/auth.py` | Signing in: settings check at start, sessions, failed attempts per address and per known browser |
| `app/categories.py` | Adding, renaming and removing categories |
| `app/schema.sql`, `app/db.py` | Tables, starter data, and upgrades of older databases (run at every start, safe to repeat) |
| `app/fetch.py` | HTTP: robots.txt, delay per site, size limit, refusal of private addresses |
| `app/extract.py` | Finds article links; extracts title, date and text |
| `app/clean.py` | Takes menus, share buttons and lists of other stories out of the text. Raise `VERSION` after changing its rules: the next start then cleans the saved articles again and translates the changed ones |
| `app/sitecheck.py` | Tests whether and how a site can be collected |
| `app/gdelt.py` | Reads GDELT files and picks links. `sources.cursor` holds the last file read |
| `app/rsshub.py` | Reads RSSHub routes, stored as `rsshub:/huanqiu/news/mil` |
| `app/match.py` | Keyword matching and duplicate detection |
| `app/collect.py` | One run: direct sites and RSSHub first, then GDELT |
| `app/model.py` | Sorts matched stories by keyword; optional AI step |
| `app/translate.py` | Offline translation of shown Chinese stories and source samples, with a small glossary of defence terms. The original is always kept |
| `app/groq.py` | The only file that calls Groq. Keeps to the limits per minute and per day, waits, and raises `BadReply` or `Unavailable`. Called by the worker from one thread |
| `app/summary.py` | Daily summary: which stories to read first, batches, checks on the answers, and `for_page()` for the Report page |
| `app/weekly.py` | Weekly report: queued on Monday or by hand, made in small saved steps, stored with its PDF |
| `app/telegram.py` | The only file that calls Telegram: connects chats, and sends each finished summary and report once per chat (`telegram_chats`, `telegram_sent`). The token is part of every address, so never log one. Only one running copy may use a token |
| `app/export.py` | PDF (`fpdf2`) and two-column Excel (`openpyxl`) exports. They use `selection()` in `app/web.py`, as the page does |
| `models/get.py` | Downloads the translation model (about 80 MB) and the PDF font (about 20 MB), checksums fixed. Runs in the Docker build |
| `app/worker.py` | Background loops: daily run, site checks, sorting, translation, `writing()` for the weekly report and the daily summary, and `messaging()` for Telegram |
| `app/web.py`, `app/templates/`, `app/static/` | The dashboard. `overview()` fills the table of stories per day; `filters()` is shared by the page, the table and the exports |
| `app/templates/usage.html` | The floating Usage window, a browser popover without scripts. Update it when a button or page changes |
| `app/static/theme.css`, `app/static/dark.css`, `app/static/art/` | The look: colours, headings, dragons. All dark colours are in `dark.css`, which `base.html` loads by the choice under Theme (cookie `look`). `design/` holds the originals and is not part of the Docker image |
| `app/start.py` | Dashboard and worker in one container, for Railway |
| `seed/keywords.csv`, `seed/sources.json` | Starter keywords and sites |
| `tests/` | Tests: `test_core.py`, `test_limits.py` (age limits, matching speed-up), `test_keywords.py` (Keywords page), `test_usage.py` (Usage window, red dot), `test_clean.py` (website text), `test_auth.py` (sign-in), `test_categories.py`, `test_new_categories.py` (the move of an old database to the new categories), `test_look.py` (light and dark), `test_groq.py` (limits and errors, with a fake Groq), `test_summary.py`, `test_weekly.py`, `test_telegram.py` (with a fake Telegram) |

### How matching works

- 1,106 keyword pairs (English and Chinese), 847 in use: the owner's 500, 235 suggested, and 112 added on 26 December 2026 for the new categories (origin `new sections`).
- Strength 2 is strong, 1 is supporting, 0 is context only.
- The category is the one with the highest score. There, a context only keyword counts like a supporting one, and a keyword in the headline counts four times. Keywords in "General China context" (`general`) are left out. Context only keywords never cause a story to be collected.
- Older databases were moved to the eight categories of 26 December 2026 once, at a start (`app/db.py`, marked in `settings`): keywords by `seed/keywords.csv`, stories sorted again, summaries and weekly reports too, weekly PDFs made again. Stories corrected by hand moved with a fixed mapping. Categories the owner added are kept. The new keywords are added once too, at the next start.
- A story is kept when its headline and opening lines mention China, Taiwan or Chinese forces **and** score 2 or more. A score of 1 there is enough if the whole article scores 4 or more.
- `keywords.ignore` lists phrases, split by `|`, in which a term does not count. Example: 南海 inside 中南海.

### How the summaries work

- A story belongs to the day it was first seen, as on the Report page. Nothing is written while a run, sorting or translation is going on; for the last two it waits 12 hours at most.
- Order: today's stories, then those left from the past 7 days. Within each, the most strong keywords first, then the most supporting ones.
- `summary_reads` holds which stories were read, so work resumes where it stopped. A batch that fails is tried again with fewer stories, and after three tries they are skipped.
- A point is dropped when it cites no story from its batch, or a figure that is clearly not in them (`invented` in `app/summary.py`). Dates, years, small numbers and numbers written as words are not checked.
- `groq_calls` counts tokens and requests over the past 24 hours. On Sunday and Monday the daily summary leaves `GROQ_WEEKLY_TOKENS` for the weekly report, until that report is made.
- Stories from earlier days are only read while `GROQ_NEXT_DAY_TOKENS` (80,000) stay free. The allowance looks back 24 hours, so on 24 December 2026 an evening backlog left nothing for the next morning.
- The weekly report is made from the daily points; a day without any gives its 12 strongest stories. A connection needs stories from more than one development, a named fact and a label.

### How duplicates are found

1. The same cleaned address is never saved twice.
2. The same or nearly the same text (MinHash, 0.7) joins an existing story, unless the figures differ. Daily bulletins reuse their wording.
3. Headlines within a day of each other that share 70% of their words (character pairs in Chinese) join one story, unless numbers or words such as east/south differ.

## Run it

```bash
docker compose up -d --build      # then open https://localhost and accept the certificate warning
docker compose logs -f worker     # watch the collector
docker compose down               # stop; data is kept
```

- `.env` needs `DOMAIN=localhost` (no port number), `DB_PASSWORD`, `SECRET_KEY` (32+ characters), `DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD` (14+ characters). `GROQ_API_KEY` and `TELEGRAM_BOT_TOKEN` are optional. Never print, commit or share this file.
- **Never run `docker compose down -v`** unless the owner asks to erase the data.
- The database volume is tied to the folder name. Renaming the folder starts an empty database.
- After changing Python code or templates, run `docker compose up -d --build` again.

## Test it

**The tests erase the database they use.** Give them a throwaway one, never the real one. They need Python 3.13.

```bash
docker run -d --name osint-test-db -e POSTGRES_USER=osint -e POSTGRES_DB=osint_test \
  -e POSTGRES_HOST_AUTH_METHOD=trust -p 127.0.0.1:5544:5432 postgres:17
python -m venv .venv
.venv/bin/pip install -r requirements.txt pytest     # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest -q tests                  # Windows: .venv\Scripts\python
docker rm -f osint-test-db
```

Expected: 252 passed. The tests use that database by default and make no downloads.

## What is proven

- All 252 tests pass.
- Two full live runs with the dashboard and worker started by `app/start.py`, on a cloud machine. The first took about 5.5 minutes and gave 52 stories, most of them on topic. The second saved no page twice.
- Read directly: Global Times, China Daily, Foreign Ministry (English), Xinhua (English China page), USNI News (headlines only).
- Read through RSSHub: Huanqiu Military and the People's Daily newspaper.
- A whole day of GDELT, about 1.2 GB. The worker used about 240 MB of memory.
- A database made by the previous version upgrades correctly.

## What is not tested

- **China Military Online, the Defence Ministry and People's Daily Military.** They use plain http, which the test network could not open. Their "Blocked" status there says nothing about the owner's connection.
- RSSHub's PLA Daily, Xinhua and Foreign Ministry routes, for the same reason.
- **Groq on real news.** On 24 December 2026 one run with the owner's key and six invented stories gave a daily summary and a weekly PDF, and the account's limits (100 requests a day, 8,000 tokens a minute) matched `config.py`. A full day of real stories, and a week with real connections, have not been tried.
- **Telegram with a real bot and chat.** The tests use a fake one.
- CGTN articles, China News Service (ECNS) and the South China Morning Post feed.
- The `rsshub` service as started by Docker Compose. RSSHub was tested on its own. It stops at start on a machine without IPv6 support (`EAFNOSUPPORT` in its log).
- Railway. The README steps come from Railway's documentation.
- The AI step with a real key, and the browser option (`INSTALL_BROWSER=true`) on a real site.

## Known problems

- `app/clean.py` knows the words of the sites seen so far. A new site can still leave a few words of its menu.
- PLA Daily pages from RSSHub often open as menu text only (`extract.junk`), so those articles are skipped.
- `articles.url` is always https and only identifies the page. Show `articles.link`: several Chinese government sites do not work on https.
- Machine translation is rough: idioms, slogans, unit names and personal names are often wrong. Add recurring terms to `GLOSSARY` in `app/translate.py`.
- Differently worded reports of one event stay separate. So do English and Chinese reports of it.
- Some off-topic stories still get through, mostly foreign military news that quotes a Chinese source.
- Most keywords belong to Military, and few to Infrastructure, Internal Security and Energy & Resources, so those sections may stay short. On a copy of the owner's data (26 December 2026), 282 of 348 stories went to Military and none to Infrastructure or Energy & Resources. The added keywords only count for stories collected later.
- Keywords are in simplified Chinese, so many Taiwanese headlines in traditional characters are missed.
- Xinhua's Chinese military page builds its list with JavaScript, so it fails without the browser option.
- When GDELT finds a page that will not open, its headline is saved and the page is not tried again.
- With the default limits, about 200 stories a day fit in the daily summary (calculated, not measured), and fewer on Sundays and Mondays. The page says how many were read.
- `GROQ_MODEL` must support strict structured outputs. For another model the Runs page says so, as far as Groq's refusal can be recognised by its words.
- The checks on summaries catch invented figures and unknown stories, not a wrong statement in words. Whether a "shared fact" is true is not checked either.

## Rules for collecting

- Follow robots.txt. Do not get around logins, paywalls or blocks, and never turn off certificate checks.
- Taiwan's Defence Ministry bars every crawler except Google, so it is marked "Not allowed". Leave it that way unless the ministry gives permission.
- Sites that restrict AI crawlers are kept to headlines and links.

## Next steps

1. Set a Groq key, compare the `GROQ_*` limits with console.groq.com/settings/limits, and read the first daily summary and weekly report against their articles.
2. Look at the Sources page after the first run, and fix the PLA and Defence Ministry sites that do not open.
3. Review about 50 stories, then adjust keyword strengths and `ignore` phrases.
4. Deploy to Railway with the README steps, RSSHub as a second service.

Ideas, not agreed yet:

- Matching traditional Chinese by converting it to simplified first
- A panel of Taiwan's daily counts of PLA aircraft and ships, as on pla-tracker.skyfaring.net
- A note when a keyword suddenly appears much more than usual

Similar projects looked at: World Monitor (AGPL-3.0), TrendRadar (GPL-3.0) and Taranis AI (EUPL-1.2). Only ideas were used. Do not copy their code without checking those licences.
