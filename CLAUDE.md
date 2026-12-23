# ChinaLens

Context for Claude Code. State as of 22 December 2026 (version 3). `README.md` has the full setup steps.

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
| Own computer first, Railway later | The owner asked for this order. Railway is easier for them than a rented server |
| Direct scraping, GDELT and RSSHub together | Scraping gives full text from chosen sites. GDELT finds links and still gives a headline when a site blocks us. RSSHub has ready-made readers for some Chinese sites. The owner asked for RSSHub to be included |
| GDELT's raw 15-minute files, not its search service or BigQuery | The search service refused most requests in testing. BigQuery needs a billing account. The files are free and need no account |
| Python, FastAPI, PostgreSQL, Docker Compose | One codebase for local use and Railway |
| Chinese is translated offline by OPUS-MT zh-en (the copy from the owner's ChinaLens 2.0), and always marked with a red dot, on the dashboard and in PDF files | The owner asked for a light, offline model that also runs on the deployed version. It needs no key. The owner asked for the dot instead of the words on 23 December 2026; the Usage window explains it, and so does one line at the top of each PDF that holds a translation |
| Design: nautical chart. White, pale blue `--water`, navy ink, magenta only for warnings, red only for the machine translation dot | Chosen with the owner, who does not want an AI-generated look. Avoid gradients, shadows, rounded cards, emoji, all-caps labels, strings of middle dots, and scripts or files from other sites |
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
| `app/config.py` | Settings from environment variables, and the categories |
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
| `app/export.py` | PDF (`fpdf2`) and two-column Excel (`openpyxl`) exports. They use `selection()` in `app/web.py`, as the page does |
| `models/get.py` | Downloads the translation model (about 80 MB) and the PDF font (about 20 MB), checksums fixed. Runs in the Docker build |
| `app/worker.py` | Background loops: daily run, site checks, sorting, translation |
| `app/web.py`, `app/templates/`, `app/static/` | The dashboard. `overview()` fills the table of stories per day; `filters()` is shared by the page, the table and the exports |
| `app/templates/usage.html` | The floating Usage window, a browser popover without scripts. Update it when a button or page changes |
| `app/start.py` | Dashboard and worker in one container, for Railway |
| `seed/keywords.csv`, `seed/sources.json` | Starter keywords and sites |
| `tests/` | Tests: `test_core.py`, `test_limits.py` (age limits, matching speed-up), `test_keywords.py` (Keywords page), `test_usage.py` (Usage window, red dot), `test_clean.py` (website text) |

### How matching works

- 994 keyword pairs (English and Chinese), 700 in use: the owner's 500 and 200 suggested.
- Strength 2 is strong, 1 is supporting, 0 is context only.
- A story is kept when its headline and opening lines mention China, Taiwan or Chinese forces **and** score 2 or more. A score of 1 there is enough if the whole article scores 4 or more.
- `keywords.ignore` lists phrases, split by `|`, in which a term does not count. Example: 南海 inside 中南海.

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

- `.env` needs `DOMAIN=localhost` (no port number), `DB_PASSWORD`, `SECRET_KEY` (32+ characters) and `DASHBOARD_PASSWORD` (10+ characters). Never print, commit or share this file.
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

Expected: 74 passed. The tests use that database by default and make no downloads.

## What is proven

- All 74 tests pass.
- Two full live runs with the dashboard and worker started by `app/start.py`, on a cloud machine. The first took about 5.5 minutes and gave 52 stories, most of them on topic. The second saved no page twice.
- Read directly: Global Times, China Daily, Foreign Ministry (English), Xinhua (English China page), USNI News (headlines only).
- Read through RSSHub: Huanqiu Military and the People's Daily newspaper.
- A whole day of GDELT, about 1.2 GB. The worker used about 240 MB of memory.
- A database made by the previous version upgrades correctly.

## What is not tested

- **China Military Online, the Defence Ministry and People's Daily Military.** They use plain http, which the test network could not open. Their "Blocked" status there says nothing about the owner's connection.
- RSSHub's PLA Daily, Xinhua and Foreign Ministry routes, for the same reason.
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
- Few stories land in "Defence diplomacy" and "India and land borders". Aircraft carrier training is often filed under weapons.
- Keywords are in simplified Chinese, so many Taiwanese headlines in traditional characters are missed.
- Xinhua's Chinese military page builds its list with JavaScript, so it fails without the browser option.
- When GDELT finds a page that will not open, its headline is saved and the page is not tried again.

## Rules for collecting

- Follow robots.txt. Do not get around logins, paywalls or blocks, and never turn off certificate checks.
- Taiwan's Defence Ministry bars every crawler except Google, so it is marked "Not allowed". Leave it that way unless the ministry gives permission.
- Sites that restrict AI crawlers are kept to headlines and links.

## Next steps

1. Look at the Sources page after the first run, and fix the PLA and Defence Ministry sites that do not open.
2. Review about 50 stories, then adjust keyword strengths and `ignore` phrases.
3. Deploy to Railway with the README steps, RSSHub as a second service.

Ideas, not agreed yet:

- Matching traditional Chinese by converting it to simplified first
- A panel of Taiwan's daily counts of PLA aircraft and ships, as on pla-tracker.skyfaring.net
- A note when a keyword suddenly appears much more than usual

Similar projects looked at: World Monitor (AGPL-3.0), TrendRadar (GPL-3.0) and Taranis AI (EUPL-1.2). Only ideas were used. Do not copy their code without checking those licences.
