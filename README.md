# ChinaLens

Collects open-source news about China's military every day, removes duplicates, sorts it by topic, and shows it on a private dashboard. It needs no paid AI and no outside account. With a key from Groq, an outside AI service, it also writes a daily summary and a weekly report, and can send both to Telegram.

News comes in three ways:

| Way | What it gives |
| --- | --- |
| Direct scraping | Full articles from any website you add |
| GDELT's free files | Headlines and links from thousands of sites. Each chosen page is opened for its text, and the headline and link are kept if it will not open |
| RSSHub | Ready-made readers for some Chinese sites, usually with full text. Your own copy starts with the rest on your computer |

There are three ways to run it. All use the same code.

## On your own computer

Needs Docker Desktop.

1. `cp .env.example .env`, then set `DOMAIN=localhost` (no port number), `DB_PASSWORD`, `SECRET_KEY` (32+ characters), `DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD` (14+ characters). `GROQ_API_KEY` and `TELEGRAM_BOT_TOKEN` can stay empty: see [Daily summary](#daily-summary) and [Telegram](#telegram)
2. `docker compose up -d --build`
3. Open <https://localhost>. The browser warns about the certificate, because it was made on your own computer. Choose Advanced, then Proceed.
4. Sign in with `DASHBOARD_USERNAME` and `DASHBOARD_PASSWORD`

**Updating from an earlier version:**

1. Copy your `.env` into the new folder, and keep the folder's old name.
2. Add `DASHBOARD_USERNAME=` with a name of your choice to `.env`, and make `DASHBOARD_PASSWORD` 14 or more characters long. **The dashboard does not start until both are done.** `docker compose logs web` then names the setting that is missing or too short.
3. For the summaries, also add `GROQ_API_KEY=` with your key. To get them in Telegram, add `TELEGRAM_BOT_TOKEN=` with the token of your bot.
4. Run `docker compose up -d --build`. Your database is updated by itself, and everyone has to sign in again.

On Railway, set the same names under Variables before you run `railway up`.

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
  --variables 'DASHBOARD_USERNAME=write-a-name-here' \
  --variables 'DASHBOARD_PASSWORD=write-a-long-password-here' \
  --variables 'TIMEZONE=Asia/Kolkata' \
  --variables 'RUN_AT=05:00' \
  --variables 'PORT=8000'
railway up --service dashboard
railway domain --service dashboard --port 8000
```

Use a new, long password (14 or more characters): anyone on the internet can reach the sign-in page. The last command prints the dashboard's address.

For the summaries, open the dashboard service, then Variables, and add `GROQ_API_KEY`. Setting it there keeps the key out of your command history. If your Groq account has other limits than those in `.env.example`, add the `GROQ_*` limits too. For [Telegram](#telegram), add `TELEGRAM_BOT_TOKEN` in the same place.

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

## Signing in

There is one username and one password, both set in `.env` (or under Variables on Railway). There is no sign-up page.

- You are signed out 12 hours after signing in. Sign out ends the session at once, and a restart does not end it.
- After 8 wrong attempts within 15 minutes from one address, sign-in is refused until the 15 minutes have passed. A restart does not reset this. There is also a limit of 100 wrong attempts from all addresses together. A browser that has signed in before has its own count, so strangers cannot lock you out of it.
- The message never says whether the username or the password was wrong.
- To change either, edit `.env` and run `docker compose up -d`. This signs out every browser.

## Daily summary

Off until you set `GROQ_API_KEY`. Get a key at <https://console.groq.com/keys>, put it in `.env`, and run `docker compose up -d`.

The summary stands at the top of the Report page: **TL;DR** gives the main events in short lines, and **Full summary** opens all points by category, with links to the original articles. It is written after collecting, sorting and translation have finished, and goes on until every story of the day is read or the day's allowance at Groq is used up.

- Stories with the most strong keywords are read first. Those that did not fit are read on later days, after that day's own stories, for up to 7 days. Until every story is read, a line below the summary says how many it covers.
- Every point must name the stories it came from. A point is dropped when it names none, or when it holds a figure that is clearly not in them. This does not catch every mistake, so check the articles before quoting.
- The points are numbered from the first category to the last. **Download summary as PDF** saves both parts, with the same links.
- When a day has no summary yet, the last one before it is shown.

**What is sent to Groq:** the headline, source, date, category and the start of the text of each story, in English where there is a translation, and later the points themselves for the weekly report. Your password, keywords and notes about websites are not sent. Without a key nothing is sent, and the rest of ChinaLens works the same.

**Limits:** ChinaLens counts what it uses and waits when it gets close. The starting values are those Groq lists for the model `openai/gpt-oss-120b`: 10 requests and 8,000 tokens a minute, 100 requests and 200,000 tokens a day. Compare them with your account's page, <https://console.groq.com/settings/limits>, and correct `GROQ_RPM`, `GROQ_TPM`, `GROQ_RPD` and `GROQ_TPD` in `.env` if they differ. On Sundays and Mondays, part of the day is kept for the weekly report (`GROQ_WEEKLY_TOKENS`, `GROQ_WEEKLY_REQUESTS`). Stories left from earlier days are only read while 80,000 tokens stay free for the next daily summary (`GROQ_NEXT_DAY_TOKENS`).

When Groq is busy or the allowance is used up, the page says so in one line and the work carries on later by itself. A wrong key or a withdrawn model is explained on the Runs page. To use another model, set `GROQ_MODEL` to one that supports strict [structured outputs](https://console.groq.com/docs/structured-outputs).

## Weekly report

Also needs `GROQ_API_KEY`. Every Monday, after the daily run, ChinaLens makes a PDF about the week before, Monday to Sunday. If the computer was off on Monday, this happens on the next day it is on.

- The **Weekly** page lists the reports. **Generate now** makes one for any of the last four weeks, or for this week so far. **Download PDF** saves it.
- The PDF holds a TL;DR in short lines, the main developments by category, and possible connections. A connection must rest on at least two different stories and name the fact they share. When there is none, the section is left out. ChinaLens cannot check that the fact is right, so read the sources.
- The names of the sources in the PDF are links to the original articles.
- It is made from the points of the daily summaries. A day without a summary gives its 12 strongest stories instead.
- The PDF is sent to the Telegram chats you connect, and to nobody else.

## Telegram

Off until you set `TELEGRAM_BOT_TOKEN`. It also needs `GROQ_API_KEY`, because without it there are no summaries to send.

1. In Telegram, open @BotFather, send `/newbot`, and copy the token it gives you.
2. Put it in `.env` as `TELEGRAM_BOT_TOKEN=` and run `docker compose up -d`. On Railway, add it under Variables.
3. On the **Runs** page, under Telegram, choose **Open the bot in Telegram** and press **Start**. For a group, choose **add the bot to it**.

Each connected chat gets the daily summary and each weekly report once, when it is finished: the title and TL;DR as a message, then the PDF. Words and PDFs are the same as on the dashboard. A weekly report made again is sent again.

- The link works once and then changes, because anyone can find a bot by its name. Reload the page to connect another chat, and do not share the link.
- To stop, write `/stop` in the chat, or press **Disconnect** on the Runs page.
- The text goes through Telegram, an outside service.
- Only one running copy of ChinaLens may use the token at a time. If your computer and Railway both run, set it on one of them, or make a second bot.
- The token controls the bot, so keep it secret. If it has leaked, send `/revoke` to @BotFather, put the new token in `.env`, and run `docker compose up -d`.

## Categories

ChinaLens starts with eight: Political, Military, Diplomatic, Economic, Technological, Infrastructure, Internal Security, and Energy & Resources. They are the headings that stories are sorted under. What is collected is still news about China's military, defence and security. The newer sections have extra keywords of their own, so that they get stories too.

A story goes to the category whose keywords count the most in it. A strong keyword counts twice as much as a supporting or context only one, and a keyword in the headline counts four times. Keywords in "General China context" are left out of this.

An older database is moved to these categories once, at the next start: its keywords, stories, daily summaries and weekly reports. The saved weekly PDFs are made again with the new headings, and the extra keywords are added. Categories you added yourself are kept.

Open **Categories** from the Keywords page to add, rename or remove one.

- A new category stays empty until keywords are added or moved to it. Stories already collected stay where they are.
- Removing one asks which category takes over its keywords and stories. Nothing is deleted. The last category, and "General China context", cannot be removed.

## How far back it collects

On the **Runs** page, choose the past 7 days (the starting choice), since the last run, or 1 to 30 days. You can also set the most new articles taken from one website per run. Both apply from the next run and never delete saved articles.

- "Since the last run" starts one day before each website was last read successfully, because sites often give a date without a time. A website that was down, or a computer that was offline, catches up by itself. The duplicate filter removes the overlap.
- Articles without a date are skipped. Each run counts them, and those that were too old. When GDELT finds an article whose page will not open, its headline is kept with the day GDELT saw it.
- When you choose a longer period, websites and RSSHub are searched again for links skipped as too old. GDELT is not, because its files are read only once. A full archive is not fetched, as most sites list only recent articles.

## Keywords

847 pairs are in use: the 500 from your dictionary, 235 suggested ones and 112 added for the newer categories. Another 259 suggested pairs are loaded but turned off. Each has a strength:

| Strength | Effect |
| --- | --- |
| Strong | One match makes an article a candidate |
| Supporting | Two matches are needed |
| Context only | Never causes an article to be kept, but helps to choose its category (place names, "exports", "press release") |

A story is kept only if its headline or opening lines also mention China, Taiwan or Chinese forces. Each keyword can have phrases in which it does not count: 南海 (South China Sea) is ignored inside 中南海, the leadership compound.

The Keywords page shows 50 at a time, with a search, filters for category, state and strength, and A to Z links. To add many, open **Add or import** and paste them under **Add many at once**, one per line as `english, chinese`. Tick keywords to turn on, turn off, move, re-weight or delete several together. There is no limit on how many you can have.

## Translation

Chinese headlines, articles and source samples are translated into English on your own machine, by the free model [OPUS-MT zh-en](https://huggingface.co/Helsinki-NLP/opus-mt-zh-en) by Helsinki-NLP (licence CC BY 4.0, converted to a compact form by Second-Dawn-Lab). The translation sends nothing to an outside service. Every translation on the dashboard is marked with a **red dot**, and the Chinese original stays beside it. PDF files use the same dot, with a line at the top that says what it means. Search finds words in both.

- The model adds about 80 MB to the Docker image and is downloaded once, during the first build. Later builds reuse it. If the download breaks, run the build again.
- To download it before building, or to copy it to another machine, run `python models/get.py` (needs `httpx`) and keep the files in `models/`.
- Headlines are translated first, then full texts, newest first. Stories already in the database are translated too.
- `TRANSLATE=false` in `.env` turns it off. `TRANSLATE_THREADS` sets how much of the processor it uses.

## The report page

The table at the top counts the stories collected per day and category, for up to 14 days. Deeper blue means more. Choose a number, a date or a category to see those stories. Inside an article, the English translation and the Chinese original stand side by side.

**Theme**, at the top of every page, sets light or dark for this browser. Without a choice, ChinaLens follows the device.

The fonts are IBM Plex Sans and, for headings, Alegreya (both SIL Open Font License 1.1). The icons are Tabler Icons (MIT). The dragons come from *Nine Dragons* by Chen Rong, 1244, Museum of Fine Arts, Boston; see `app/static/art/SOURCES.txt` for the licence notes. All are stored in `app/static`, so the pages load nothing from other sites.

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
- The summaries are written by an AI model and can be wrong. Open the articles before quoting them.
- Translations are made by a small offline model. Military terms, unit names and slogans are sometimes wrong, so check the original before quoting.
- Reports with similar headlines, published within a day of each other, are grouped as one story. Differently worded reports of the same event stay separate.

## Code

`app/sitecheck.py` tests a website, `app/collect.py` runs the daily collection, `app/gdelt.py` and `app/rsshub.py` read those two services, `app/match.py` handles keywords and duplicates, `app/model.py` sorts stories (and holds an optional AI step, off without a key), `app/groq.py` sends requests to Groq within its limits, `app/summary.py` and `app/weekly.py` write the summaries, `app/telegram.py` sends them to Telegram, `app/categories.py` changes the categories, `app/auth.py` handles signing in, `app/web.py` is the dashboard. Tests need a PostgreSQL database, which they erase: `DATABASE_URL=... python -m pytest tests`.
