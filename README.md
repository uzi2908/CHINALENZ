# ChinaLens

Collects open-source news about China's military every day, removes duplicates, sorts it by topic, and shows it on a private dashboard. It needs no paid AI.

News comes in three ways:

| Way | What it gives |
| --- | --- |
| Direct scraping | Full articles from any website you add |
| GDELT's free files | Headlines and links from thousands of sites. Each chosen page is opened for its text, and the headline and link are kept if it will not open |
| RSSHub | Ready-made readers for some Chinese sites, usually with full text. Your own copy starts with the rest on your computer |

There are three ways to run it. All use the same code.

## On your own computer

Needs Docker Desktop.

1. `cp .env.example .env`, then set `DOMAIN=localhost` (no port number), `DB_PASSWORD`, `SECRET_KEY` (32+ characters) and `DASHBOARD_PASSWORD` (10+ characters)
2. `docker compose up -d --build`
3. Open <https://localhost>. The browser warns about the certificate, because it was made on your own computer. Choose Advanced, then Proceed.
4. Sign in with `DASHBOARD_PASSWORD`

**Updating from an earlier version:** copy your `.env` into the new folder, keep the folder's old name, and run `docker compose up -d --build`. Your database is updated by itself.

The first collection starts by itself after the sites have been checked. The first GDELT read downloads about 1.2 GB; later runs download only what is new, about the same for each full day. To skip GDELT, pause it on the Sources page.

Stop it with `docker compose down`. Your data is kept. `docker compose down -v` also erases the data.

## On Railway

Railway runs one container for the dashboard and collector, plus its own PostgreSQL. `docker-compose.yml`, `.env` and Caddy are not used there. From this folder:

```bash
npm i -g @railway/cli
railway login
railway init
railway add --database postgres
railway add --service dashboard \
  --variables 'DATABASE_URL=${{Postgres.DATABASE_URL}}' \
  --variables "SECRET_KEY=$(openssl rand -hex 24)" \
  --variables 'DASHBOARD_PASSWORD=write-a-long-password-here' \
  --variables 'TIMEZONE=Asia/Kolkata' \
  --variables 'RUN_AT=05:00' \
  --variables 'PORT=8000'
railway up --service dashboard
railway domain --service dashboard --port 8000
```

Use a new, long password: anyone on the internet can reach the sign-in page. The last command prints the dashboard's address.

To add RSSHub as a second service (it uses about 255 MB of memory when idle):

```bash
railway add --service rsshub --image diygod/rsshub:2026-12-22 \
  --variables 'NODE_ENV=production' --variables 'CACHE_TYPE=memory' --variables 'PORT=1200'
railway variable set 'RSSHUB_URL=http://rsshub.railway.internal:1200' --service dashboard
```

Do not give RSSHub a public domain: only the dashboard needs it. Without `RSSHUB_URL`, everything else still works.

Keep it at one replica, and leave serverless sleeping off, or the daily run will not start. Run `railway up --service dashboard` again after any code change. For backups, open the Postgres service, then Backups, and turn on a daily schedule.

## On a rented server

You need Ubuntu, 2 GB of memory (4 GB with the browser option), 20 GB of disk, and a domain name with an A record pointing at the server.

1. Install Docker: <https://docs.docker.com/engine/install/ubuntu/>
2. Copy this folder to the server and open it: `cd osint-dashboard`
3. `cp .env.example .env`, then fill it in: `nano .env`
4. Allow ports 80 and 443 if the server has a firewall
5. `docker compose up -d --build`
6. Open `https://your-domain` and sign in

**Wherever you host it, pay for a short period first.** Chinese government sites may block some hosting providers. Open Sources and see which sites say "Ready to start".

## First use

1. **Sources**: each site is checked by itself after the first start. Sites that pass start collecting by themselves. Open one to see its sample articles, or to pause it.
2. **Runs**: the first run starts by itself. After that it runs daily at `RUN_AT`, or when you press **Run now**.
3. **Report**: stories from the direct sites and RSSHub appear within minutes, and those from GDELT at the end of the run.

Check about 50 stories in the first week, and press **Not defence related** on any that do not belong.

The **Usage** button at the top of every page opens a small window that explains how to use ChinaLens.

## How far back it collects

On the **Runs** page, choose the past 7 days (the starting choice), since the last run, or 1 to 30 days. You can also set the most new articles taken from one website per run. Both apply from the next run and never delete saved articles.

- "Since the last run" starts one day before each website was last read successfully, because sites often give a date without a time. A website that was down, or a computer that was offline, catches up by itself. The duplicate filter removes the overlap.
- Articles without a date are skipped. Each run counts them, and those that were too old. When GDELT finds an article whose page will not open, its headline is kept with the day GDELT saw it.
- When you choose a longer period, websites and RSSHub are searched again for links skipped as too old. GDELT is not, because its files are read only once. A full archive is not fetched, as most sites list only recent articles.

## Keywords

700 pairs are in use: the 500 from your dictionary and 200 suggested ones. Another 294 suggested pairs are loaded but turned off. Each has a strength:

| Strength | Effect |
| --- | --- |
| Strong | One match makes an article a candidate |
| Supporting | Two matches are needed |
| Context only | Recorded, but never enough alone (place names, "exports", "press release") |

A story is kept only if its headline or opening lines also mention China, Taiwan or Chinese forces. Each keyword can have phrases in which it does not count: 南海 (South China Sea) is ignored inside 中南海, the leadership compound.

The Keywords page shows 50 at a time, with category tabs, a search, and A to Z links. To add many, open **Add many at once** and paste one per line as `english, chinese`. Tick keywords to turn on, turn off, move, re-weight or delete several together. There is no limit on how many you can have.

## Translation

Chinese headlines, articles and source samples are translated into English on your own machine, by the free model [OPUS-MT zh-en](https://huggingface.co/Helsinki-NLP/opus-mt-zh-en) by Helsinki-NLP (licence CC BY 4.0, converted to a compact form by Second-Dawn-Lab). Nothing is sent to an outside service. Every translation on the dashboard is marked with a **red dot**, and the Chinese original stays beside it. PDF files use the same dot, with a line at the top that says what it means. Search finds words in both.

- The model adds about 80 MB to the Docker image and is downloaded once, during the first build. Later builds reuse it. If the download breaks, run the build again.
- To download it before building, or to copy it to another machine, run `python models/get.py` (needs `httpx`) and keep the files in `models/`.
- Headlines are translated first, then full texts, newest first. Stories already in the database are translated too.
- `TRANSLATE=false` in `.env` turns it off. `TRANSLATE_THREADS` sets how much of the processor it uses.

## The report page

The table at the top counts the stories collected per day and category, for up to 14 days. Deeper blue means more. Choose a number, a date or a category to see those stories. Inside an article, the English translation and the Chinese original stand side by side.

The font is IBM Plex Sans (SIL Open Font License 1.1) and the icons are Tabler Icons (MIT). Both are stored in `app/static`, so the pages load nothing from other sites.

## Exports

- **Report page:** every section has **Export PDF** (headline, Chinese original, excerpt, source, date, link) and **Export Excel** (two columns: headline and link). The buttons at the top export everything shown. Files follow the filters on the page, up to 400 stories.
- **Inside an article:** **Export PDF** gives the full machine translation followed by the full Chinese original, with links to every outlet that carried the story.

The PDFs use the free font Noto Sans SC (SIL Open Font License 1.1), which `models/get.py` downloads during the first build.

## Adding an RSSHub route

Find a route on [docs.rsshub.app](https://docs.rsshub.app/routes/), then add it on the Sources page as `rsshub:/huanqiu/news/mil`.

## Looking after it

| Task | Command |
| --- | --- |
| See what the collector is doing | `docker compose logs -f worker` |
| Apply a changed `.env` | `docker compose up -d` |
| Update after code changes | `docker compose up -d --build` |
| Restore a backup | `docker compose stop web worker`, then `docker compose exec -T db pg_restore -U osint -d osint --clean --if-exists < backups/osint-DATE.dump`, then `docker compose start web worker` |

Backups are written to `backups/` on the same server. Copy them elsewhere now and then.

## How it treats websites

- It follows robots.txt, waits between requests, and says it is a bot.
- Sites that restrict AI crawlers are kept to headlines and links.
- It does not get around logins, paywalls or blocks.
- Website text such as menus, share buttons and lists of other stories is taken out of every article, also those saved earlier. When no real text is left, the headline and link are kept.
- Pages that hold only menu text are not saved. Older ones are moved to **Filtered out**.

## Known limits

- The same event reported in Chinese and in English appears as two stories.
- Translations are made by a small offline model. Military terms, unit names and slogans are sometimes wrong, so check the original before quoting.
- Reports with similar headlines, published within a day of each other, are grouped as one story. Differently worded reports of the same event stay separate.

## Code

`app/sitecheck.py` tests a website, `app/collect.py` runs the daily collection, `app/gdelt.py` and `app/rsshub.py` read those two services, `app/match.py` handles keywords and duplicates, `app/model.py` sorts stories (and holds an optional AI step, off without a key), `app/web.py` is the dashboard. Tests need a PostgreSQL database, which they erase: `DATABASE_URL=... python -m pytest tests`.
