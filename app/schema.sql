CREATE TABLE IF NOT EXISTS sources (
  id serial PRIMARY KEY,
  name text NOT NULL,
  url text NOT NULL UNIQUE,              -- section page, home page or feed
  kind text NOT NULL,
  lang text NOT NULL DEFAULT 'en',
  method text,                           -- feed | sitemap | page, set by the checker
  feed_url text,
  link_regex text,                       -- optional rules proposed by the AI step
  title_css text, date_css text, body_css text,
  needs_browser boolean NOT NULL DEFAULT false,
  headline_only boolean NOT NULL DEFAULT false,
  -- unchecked | checking | ready | needs_browser | blocked | not_allowed | failed
  check_status text NOT NULL DEFAULT 'unchecked',
  check_report jsonb NOT NULL DEFAULT '{}',
  checked_at timestamptz,
  active boolean NOT NULL DEFAULT false,
  paused boolean NOT NULL DEFAULT false, -- switched off by the user: never switched on automatically
  cursor text,                           -- GDELT only: the newest file already read
  last_ok_at timestamptz,
  last_error text,
  fail_count int NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS keywords (
  id serial PRIMARY KEY,
  en text NOT NULL,
  zh text NOT NULL DEFAULT '',
  category text NOT NULL,
  weight int NOT NULL DEFAULT 2 CHECK (weight IN (0, 1, 2)),  -- context only | supporting | strong
  origin text NOT NULL DEFAULT 'added',  -- your list | suggested | added
  enabled boolean NOT NULL DEFAULT true,
  ignore text                            -- phrases, split by |, in which the term does not count
);
CREATE UNIQUE INDEX IF NOT EXISTS keywords_en ON keywords (lower(en));
CREATE TABLE IF NOT EXISTS stories (
  id serial PRIMARY KEY,
  -- unmatched | pending | submitted | relevant | rejected | needs_review
  status text NOT NULL,
  category text,
  tags text[] NOT NULL DEFAULT '{}',
  title_en text,
  summary_en text,
  reason text,
  classified_by text,                    -- model id, or 'keywords'
  attempts int NOT NULL DEFAULT 0,
  published_on date,
  first_seen timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS stories_view ON stories (status, first_seen DESC);
CREATE TABLE IF NOT EXISTS articles (
  id serial PRIMARY KEY,
  story_id int NOT NULL REFERENCES stories(id) ON DELETE CASCADE,
  source_id int NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
  url text NOT NULL UNIQUE,              -- cleaned address
  title text NOT NULL,
  body text NOT NULL DEFAULT '',
  lang text NOT NULL,
  published_on date,
  fetched_at timestamptz NOT NULL DEFAULT now(),
  text_hash text NOT NULL,
  minhash bytea,
  numbers text[] NOT NULL DEFAULT '{}',
  keyword_ids int[] NOT NULL DEFAULT '{}',
  outlet text                            -- the website, for links found through GDELT
);
CREATE INDEX IF NOT EXISTS articles_story ON articles (story_id);
CREATE INDEX IF NOT EXISTS articles_hash ON articles (text_hash);
CREATE INDEX IF NOT EXISTS articles_recent ON articles (fetched_at);
CREATE TABLE IF NOT EXISTS links (        -- every link tried, so none is fetched twice
  url text PRIMARY KEY,
  outcome text NOT NULL,                 -- saved | old | undated | empty | error | disallowed
  attempts int NOT NULL DEFAULT 1,
  last_try timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS runs (
  id serial PRIMARY KEY,
  trigger text NOT NULL,                 -- schedule | manual | first
  state text NOT NULL DEFAULT 'queued',  -- queued | running | done | failed
  requested_at timestamptz NOT NULL DEFAULT now(),
  started_at timestamptz,
  finished_at timestamptz,
  stats jsonb NOT NULL DEFAULT '{}',
  error text
);
CREATE TABLE IF NOT EXISTS batches (
  id text PRIMARY KEY,
  submitted_at timestamptz NOT NULL DEFAULT now(),
  finished boolean NOT NULL DEFAULT false
);
-- Columns added after the first version
ALTER TABLE keywords ADD COLUMN IF NOT EXISTS ignore text;
ALTER TABLE sources ADD COLUMN IF NOT EXISTS paused boolean NOT NULL DEFAULT false;
ALTER TABLE sources ADD COLUMN IF NOT EXISTS cursor text;
ALTER TABLE articles ADD COLUMN IF NOT EXISTS outlet text;
-- Machine translation of Chinese articles
ALTER TABLE articles ADD COLUMN IF NOT EXISTS title_en text;
ALTER TABLE articles ADD COLUMN IF NOT EXISTS body_en text;
ALTER TABLE articles ADD COLUMN IF NOT EXISTS translated_by text;
ALTER TABLE articles ADD COLUMN IF NOT EXISTS translate_attempts int NOT NULL DEFAULT 0;
ALTER TABLE articles ADD COLUMN IF NOT EXISTS translate_version int NOT NULL DEFAULT 1;
ALTER TABLE articles ADD COLUMN IF NOT EXISTS link text;  -- the address as found. "url" always says https, which some sites do not have
CREATE TABLE IF NOT EXISTS settings (    -- choices made on the dashboard
  key text PRIMARY KEY,
  value text NOT NULL
);
ALTER TABLE runs ADD COLUMN IF NOT EXISTS since date;  -- the run took articles from this day on
ALTER TABLE links ADD COLUMN IF NOT EXISTS published date;  -- known for links skipped as too old, so a longer limit can try them again
-- Categories, editable on the dashboard. "general" is fixed in config.py and never listed here
CREATE TABLE IF NOT EXISTS categories (
  key text PRIMARY KEY,                  -- stays the same when the name changes
  name text NOT NULL,
  position serial
);
CREATE UNIQUE INDEX IF NOT EXISTS categories_name ON categories (lower(name));
-- Signing in
CREATE TABLE IF NOT EXISTS sessions (
  id text PRIMARY KEY,                   -- a hash: the cookie holds the real value
  csrf text NOT NULL,
  account text NOT NULL,                 -- fingerprint of the username and password, so changing them ends every session
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS failed_logins (
  ip text NOT NULL,
  at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS failed_logins_at ON failed_logins (at);
-- Summaries written by Groq
CREATE TABLE IF NOT EXISTS groq_calls (  -- what was used, to stay under the daily limits
  id serial PRIMARY KEY,
  at timestamptz NOT NULL DEFAULT now(),
  purpose text NOT NULL,                 -- daily | weekly
  tokens int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS groq_calls_at ON groq_calls (at);
CREATE TABLE IF NOT EXISTS summaries (   -- one per day, by the day stories were first seen (as on the Report page)
  day date PRIMARY KEY,
  state text NOT NULL DEFAULT 'writing', -- writing | waiting | done
  brief text NOT NULL DEFAULT '',        -- the TL;DR, one short line for each event
  points jsonb NOT NULL DEFAULT '[]',    -- [{"category": key, "text": "...", "story_ids": [1, 2]}]
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS summary_reads ( -- progress: which stories were read, so work resumes where it stopped
  story_id int PRIMARY KEY REFERENCES stories(id) ON DELETE CASCADE,
  day date NOT NULL,
  outcome text NOT NULL,                 -- read | skipped
  at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE summaries ADD COLUMN IF NOT EXISTS brief_points int[] NOT NULL DEFAULT '{}';  -- the points the brief was made from, by place in the list
ALTER TABLE summaries ADD COLUMN IF NOT EXISTS brief_style int NOT NULL DEFAULT 1;  -- 1 a paragraph, 2 short lines. Recent paragraphs are written again
ALTER TABLE summaries ADD COLUMN IF NOT EXISTS brief_tries int NOT NULL DEFAULT 0;  -- failed tries since the last good brief
ALTER TABLE stories ADD COLUMN IF NOT EXISTS summary_tries int NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS weekly (
  start date PRIMARY KEY,                -- a Monday
  finish date NOT NULL,                  -- the Sunday after it
  state text NOT NULL DEFAULT 'queued',  -- queued | writing | waiting | done | failed
  trigger text NOT NULL DEFAULT 'schedule', -- schedule | manual
  report jsonb,                          -- the finished report and its PDF. Both stay until a newer one is ready
  pdf bytea,
  attempts int NOT NULL DEFAULT 0,
  requested_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);
ALTER TABLE weekly ADD COLUMN IF NOT EXISTS pdf_layout int NOT NULL DEFAULT 1;  -- an older layout is made again from the saved report
ALTER TABLE weekly ADD COLUMN IF NOT EXISTS draft jsonb;  -- the work so far on a newer one, so it resumes where it stopped
-- Telegram
CREATE TABLE IF NOT EXISTS telegram_chats (  -- chats connected with the link on the Runs page
  id bigint PRIMARY KEY,
  name text NOT NULL DEFAULT '',
  added_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS telegram_sent (   -- so that nothing is sent twice, also after a restart
  chat bigint NOT NULL REFERENCES telegram_chats(id) ON DELETE CASCADE,
  item text NOT NULL,                    -- which daily summary or weekly report
  part text NOT NULL,                    -- text | pdf
  at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (chat, item, part)
);
