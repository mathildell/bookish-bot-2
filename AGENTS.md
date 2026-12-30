# AGENTS.md

Guidance for AI coding agents working in this repository.

## Project

`bh2` is the "Bookish Hideaway" Discord bot. We're working on migrating features from the previous project, written in Ruby on Rails. The list of old features are available in `docs/Old project features.md`. 

Implemented features:
- **Booster reacts** — auto-react to messages that mention a registered booster's
  name/nickname. The react is a server emoji or an uploaded image, which is
  turned into an application emoji.
- **Booster roles** — let boosters rename/recolour a custom role an admin linked
  to them.
- **Levels** — members earn XP from messages; each level grants the configured
  reward role. `/xp leaderboard` switches between all-time and the current
  Monday-to-Sunday week. A top-10 weekly leaderboard is posted at the first
  daily reset of each week (Monday), which is also when the weekly totals roll over. Admins
  can grant additive role- and channel/thread-based message XP boosts via
  `/xp boosts set|remove`. Each reward role's icon is mirrored as an
  application emoji (uploaded, replaced or deleted as rewards and role icons
  change, and reconciled on startup) and shown in `/xp rewards list`.
- **Book reviews** — every 30 minutes, read each member's Goodreads profile
  "recent updates" (spaced out between members) and post new reviews to the
  configured channel (each entry at most once per 24h). New reviews are enriched
  from the review page using a dedicated account's saved cookie (`/settings`),
  giving full text, precise rating, shelves/tags and cover; spoilers stay
  redacted as `(view spoiler)`. Without a cookie nothing is posted: new reviews
  are held until an admin sets one.
- **Book releases** — track upcoming Goodreads/NetGalley books (scraped with a
  headless browser) and announce them: an overview on the 1st of each month and
  the day's releases every day. The overview goes out at the daily reset and the day's releases an hour after it. Releases are pruned from the database after a
  configurable retention window (default 30 days). Each release carries a
  guild-unique `reference` handle (title's first two words, then three, then a
  random suffix); commands accept either the numeric id or the handle.
- **Introductions** — admins configure an intro channel and its questions; a
  sticky message's button lets members post (and later edit) a single
  introduction.
- **Pinned forum reference** — when a new thread/post is created in the
  configured forum channel, repost a fixed reference message into it and pin it.
- **Ticketing** — admins set a read-only panel channel and the role pinged for
  tickets. Members use the panel button to open a private thread named
  `Display name's ticket #n`; the pinned ticket message pings the opener and the
  admin role. The opener or a ticket admin can close it via the button or
  `/tickets close`, which locks/archives the thread, prefixes its name with
  `[Resolved]`, and posts a summary in the updates channel. A Reopen button
  lives for two hours; `/tickets reopen` lets admins reopen later.
- **Bot actions** — `/bot say` lets admins post a message as the bot into any
  channel or thread, optionally as a reply; `/bot react` adds an emoji reaction
  to a message.
- **Streaks** — members register a daily reading goal (amount, unit, timezone,
  reminder schedule) with `/streak register` (first time only) and change it
  with `/streak edit`. They log each day; missing a day closes the streak; a
  normal rescue repairs it within 24h, a golden one within 5 days. Every 5
  logged days completes a level (XP into the normal level system, plus a
  rescue and a generated coupon image; every 50 levels a golden rescue; every
  365 days a celebration). An
  hourly task sends reminders (picked at random from a list of phrasings) and
  closes due streaks, notifying the admins' updates channel
  (`bot_updates_channel_id`) about each closure; daily logs are purged after a
  configurable retention window (default 90 days) while streak totals persist.
  `/streak admin dryrun` toggles XP gain off while still showing what would
  have been earned.
- **Settings** — `/settings list|edit` let admins view and set the bot's runtime
  settings: the daily cleanup retention windows (old releases, streak logs), the
  review repost cooldown, the daily reset hour (UTC) shared by the weekly XP rollover,
  releases and the bi-weekly theme, the admins' updates channel, the transparent embed
  background, the default embed colour, the coupon fallback image, the buddy
  read forum channel + reference message link and the Goodreads session cookie
  (write-only; only set/none is shown). This is the home for values that used to
  live in `config.yaml`.
- **Chatbot** — `/chatbot` groups a settings overview (`/chatbot settings`: on/off, model and reachability, limits, prompt overrides), an on/off toggle for the AI replies (while off, members get a short notice and Ollama is never contacted), model selection (a chat model for replies and a persona-free utility model for structured tasks such as reminders), prompt overrides (persona/name/biography instructions), and member userinfo (moved from `/bio`). Member bios are auto-cleared when they leave the server.
- **Bi-weekly themes** — admins maintain a deck of theme cards; members can search the deck (`/biweekly-theme cards search`) and suggest cards (`/biweekly-theme cards suggest`), which admins approve or refuse; every two weeks the bot posts one unsent card when the configured start weekday begins at the daily reset (XP payout at the reset, card 10 minutes later) in the configured channel (optional role ping). The prompt and optional description are rendered in white onto `assets/weeklytheme/template.png` with the period running from the start day (the posting day) through the next 13 days; the image is attached directly to the Discord message, with the prompt as message content. Each post is pinned in the channel, unpinning the previous card's post. Cards retire once posted and the deck resets when empty; missed runs are skipped. `/biweekly-theme force` posts one now (consuming a card without affecting the schedule). Render failures notify the updates channel once and skip that run, with no fallback image. CSV import with duplicate protection. Submissions are marked by admins: any
  message in the theme channel since the card's post that the bot or a member with Manage
  Server reacted to with the submission emoji (`/biweekly-theme emoji set`,
  default `biweekly_theme.settlement.emoji`) counts, once per author. When the
  next card is due the bot starts a saved `ThemeCycle`: it picks the winner and
  pays 1000 XP to every participant plus 1000 to the winner in one transaction
  (with `settled_message_id`), announces one summary embed with level progress
  and the `/randomize` roulette (rigged to the saved winner), then waits 10
  minutes before posting. A restart resumes the cycle (the announcement is
  replayed until done; runs older than 12h are dropped); startup only resumes,
  never starts one. `/biweekly-theme dryrun [channel]` replays the whole
  presentation for the ongoing card without paying, pinging or posting a card.
  `/biweekly-theme force` does not settle.
- **Reminders** — members set one-off or recurring reminders (`/reminder
  add|edit|remove|list`) that fire in a chosen timezone (defaulting to a zone
  named in the schedule, then the streak timezone, then UTC) and are posted in
  the channel they were created in, pinging the owner. A reminder is a message
  and a schedule in natural language: the local LLM (`ChatService.complete_json`)
  only extracts fields (repeat, time, weekday, "every N", month day/offset,
  "in x minutes", timezone), and code validates and resolves them into a
  normalized `Schedule` (once; daily; weekly on one or several weekdays; monthly
  on a day, days before the month's end or the Nth/last weekday, every N months;
  yearly; N-day/N-week intervals; rolling every 30 min-7 days; minute precision,
  9:00 default). It requires the chatbot toggle to
  be on. Add/edit with a schedule first shows an ephemeral Save/Cancel preview of
  what the model understood; nothing is stored until Save. Monthly reminders take a fixed day (clamped in short months) or days
  before the month's end. Admins can post a reminder in another channel and
  ping a role alongside its owner. Each post carries Mark completed and Snooze
  buttons (2h lifetime) usable by the owner and members with the pinged role;
  the snooze popup chooses 1-30 minutes/hours/days, deletes the original post,
  and the reposted reminder is titled `Snoozed: …`. `/reminder list` shows every
  reminder to admins and the member's own to everyone else. Reminders missed
  while offline post if at most 24h late.
- **Birthdays** — members register a yearless birthday and optional timezone
  (defaulting to their streak timezone, then UTC); admins configure the
  announcement channel and a temporary role. At local midnight the bot pings the
  member, posts an embed with a random title from `texts/`, a random admin-added
  description and image, and pays 5000 XP through the normal level system.
  Admins maintain separate message and image pools, optionally tied to one
  member, with a shared filterable list. Feb 29 is celebrated on Feb 28 in
  non-leap years, missed announcements catch up later the same local day, and
  `/birthday force` posts a full celebration on demand.
- **Monthly TBR** — members post one monthly reading list in their own thread
  of a TBR forum (first message by the thread owner with the month in a heading,
  from 7 days before the 1st to a configurable number of days after it). The bot
  warns (with a Dismiss button for the thread owner) when a tracked list is or
  is edited over the length limit and keeps a warning reaction on it until it
  fits again,
  welcomes new threads (reposting the
  `/tbr welcome set` message like the buddy-read reference, else built-in text), reacts to the tracked list (emoji set with `/tbr emoji set`) and pins it until tracking stops (including an edit that removes its heading) or its month is tallied, keeps a pinned participant
  list per month (per-month title emoji, redrawn on changes and hourly; first posted only once
  the month has started and earlier months are tallied, unpinned but kept once
  results are posted) in the masterpost thread, pings participants 2 days before the
  tally (embed with each list's current read/partial counts), and at the daily reset on the 1st counts each list: code splits the post into lines and reads them through the legend (symbol lines made of status wording, `tags` and headings, via a wording dictionary), with a fully struck-through line a DNF only when nothing else gives it a status, rated books read, status labels and legend-like lines opening sections, check marks and names like `:read:` taken at face value, plain captions and remarks dropped, and the utility model only deciding markers still unexplained, hinted by the legend saved from the member's first thread post (re-read every time the list is counted) (read = 1, partial = 0.5 for a DNF or "made progress"; XP = 1000 for taking part plus configurable maximum (default 500) x share, none for XP-frozen members), then posts a review in the updates channel where admins adjust counts or re-read lists (unreadable ones need one of the two) and press Publish, which
  pays XP once per entry and posts the leaderboard (`/tbr dryrun` previews the review too). `/tbr` is admin-only (channel, masterpost,
  welcome, emoji, xp, window, limit, view, planning set/remove/list, dryrun). The bot is single-server,
  so the TBR tables have no guild column.
- **Ping** — `/ping` replies with a friendly note and the bot's latency.

The list of commands from the bot lives in the README.md.

Stack: Python 3.14, [discord.py](https://discordpy.readthedocs.io/) 2.x,
SQLAlchemy 2 (async) + aiomysql, MySQL, PyYAML.

## Setup

Dependencies live in the repo-local virtualenv (`.venv`):

```bash
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium  # browser used by the book release scraper
```

On Linux the browser also needs system libraries; `update.sh` runs
`playwright install-deps chromium` (via sudo) for that. Without them Chromium
fails with "error while loading shared libraries".

Configuration is a single `config.yaml` (gitignored). Copy the example and fill
it in:

```bash
cp config.example.yaml config.yaml
```

MySQL for local development:

```bash
docker compose up -d mysql
```

## Running

```bash
.venv/bin/python run.py
```

The entrypoint is `run.py` → `bot.main.run()`. Slash commands are synced to the
configured guild on startup.

## Testing

There is no test runner dependency; tests use the standard library:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

There is no linter/formatter configured. At minimum, keep the tree importing and
compiling:

```bash
.venv/bin/python -m compileall -q bot tests run.py
```

## Layout

```
run.py                     entrypoint
bot/
  main.py                  bot wiring (events, intents, startup)
  client.py                BookishBot (commands.Bot with typed services/settings) + bot_of(interaction)
  config.py                config.yaml loader
  db.py                    async engine/session helpers
    models.py                SQLAlchemy models (BoosterReact, BoosterRole, UserXP,
                           WeeklyXP, WeeklySetting, LevelReward,
                           XpBoost, ReviewFeed,
                           ReviewEntry, ReviewSetting, IntroQuestion,
                           IntroSetting, IntroPost, TicketSetting, Ticket,
                           BookRelease, ReleaseSetting, ReleaseEditDraft,
                           StreakGoal, Streak, StreakLog, StreakSetting,
                           BiweeklyThemeCard, BiweeklyThemeSuggestion,
                           BiweeklyThemeSetting, ViewMessage, MemberProfile,
                           BotSetting, Reminder, ReminderSnooze, Birthday,
                           BirthdaySetting, BirthdayMessage, BirthdayImage,
                           TbrSetting, TbrMonth, TbrEntry, TbrLegend)
  jobs.py                  keeps scheduled jobs running on errors and alerts admins
  notifications.py         level-up, streak-closed and theme-failure announcements
  commands/
    booster.py             /booster root group
    booster_react.py       /booster react ...
    booster_role.py        /booster role ...
    level.py               /xp root group + level/leaderboard/weekly/add/remove/freeze/unfreeze
    level_rewards.py       /xp rewards ...
    level_boosts.py        /xp boosts ...
    reviews.py             /reviews root group + feed add/remove/list, channel, repost
    releases.py            /releases group + add/update/search/list/remove, channel, role, force
    intro.py               /intro group + sticky button/modal + question manager
    streaks.py             /streak group + register buttons/hour select, log/today/view/leaderboard, admin log
    reminders.py           /reminder group + add/edit/remove/list + complete/snooze buttons
    birthdays.py           /birthday group + set/remove/list/channel/role, message and
                           image pools, shared content list, force
    tickets.py             /tickets group + panel/close/reopen buttons
    tbr.py                 /tbr group + month-end review buttons
    bot.py                 /bot root group (say/edit/react)
    bot_say.py             /bot say (post a message as the bot)
    bot_edit.py            /bot edit (replace a message the bot sent)
    bot_react.py           /bot react (add an emoji reaction to a message)
    chat.py                /chat + mention replies
    chatbot.py             /chatbot group (settings/toggle/model/prompt/userinfo)
    biweekly_theme.py      /biweekly-theme group + cards/channel/role/schedule
    settings.py            /settings group + list/edit (typed bot settings)
    ping.py                /ping (is the bot awake?)
    randomize.py           /randomize + reroll button
    autocomplete.py        autocomplete callbacks shared by several groups (timezones)
    checks.py              shared permission checks
    listing.py             shared pagination + list-embed helpers
    views.py               shared timed-view base, author/tracking checks, respond()
  services/
    booster_react.py       react matching + CRUD
    booster_role.py        role links + reconcile poll
    channels.py            channel resolution (text, notify, updates) shared by commands and startup
    embeds.py              new_embed (default colour) + transparent background helper
    chat.py                local LLM client (models, prompt, cooldowns, requests)
    coupons.py             streak coupon rendering
    image_hosting.py       imgbb/tmpfiles uploads + image verification
    image_text.py          shared image text fitting/wrapping
    theme_images.py        bi-weekly theme rendering onto the template
    theme_submissions.py   theme participants (admin reactions), XP payout + winner draw
    roulette.py            roulette animation shared by /randomize and the theme draw
    level.py               XP curve + per-user XP storage + weekly tracking
    level_rewards.py       level -> reward role links + role sync + icon emojis
    xp_boosts.py           XP boost storage/lookup
    member_profiles.py     member bios used as chat context
    members.py             guild member resolution
    reference.py           pinned reference message for new forum threads
    reviews.py             Goodreads profile fetch/parse + review poll
    hours.py               hour-of-day validation shared by reminders and themes
    html.py                shared HTML -> Discord markdown converter
    text.py                shared text truncation + ordinals
    search.py              case/punctuation-insensitive search keys
    release_sources.py     Playwright scraper + Goodreads/NetGalley parsers
    releases.py            release CRUD + embeds + daily/monthly announcements
    intro.py               intro channel/questions/answers + embed building
    streaks.py             streak rules (XP, slots, rescues) + log/close/revive/purge/leaderboards
    reminders.py           Schedule model, next-run rules, staleness + CRUD/snooze delivery
    reminder_interpreter.py natural-language schedule -> Schedule (LLM extraction + resolution)
    birthdays.py           birthday dates/content/roles + XP gift + local-midnight posting
    biweekly_theme.py      theme deck/schedule/due-post helpers + validation
    tickets.py             ticket settings/tickets + embeds + Reopen button expiry
    view_messages.py       tracked public views (restore/expiry/purge)
    tbr.py                 monthly TBR window/heading/scoring rules + persistence
    tbr_reader.py          wording dictionary + legend/tag/heading reader that counts a TBR list; utility model fallback for unexplained markers
    tbr_events.py          TBR welcome, tracking, participant list, reminder, tally
    reset.py               bot-wide daily reset clock (reset days, weekly/release/theme timing)
    timezones.py           IANA timezone search/validation + naive-UTC helpers shared by streaks, reminders and birthdays
    weekdays.py            weekday names shared by reminders and themes
    settings.py            bot-wide settings (updates channel, embed image/colour)
  texts/                   user-facing strings (YAML, one file per component)
tests/                     unittest suite
scripts/                   one-off utilities (imports + schema migrations)
docs/                      may be outdated — do not treat as source of truth
bookishhideaway/           archived old Ruby project — out of scope, ignore
```

## Conventions

- **Do not overwrite changes humans made in-between prompts.** Be careful to always be working with the latest file version before writing changes. 
- **All user-facing text lives in `bot/texts/`.** Look it up with
  `t("dotted.key", **variables)`. Nothing that a Discord user can read (command
  descriptions, parameters, responses, embed labels, button labels, audit-log
  reasons) may be hardcoded in Python.
- **Group texts by component, not by where they are used.** One YAML file per
  component; e.g. pagination text belongs under `components.pagination`, booster
  text under `booster.*`. Shared strings (used by more than one command) get a
  shared key rather than a duplicate.
- **No dead text.** A key must be referenced from code; remove keys when their
  feature is removed. `tests` and PR review should catch drift.
- **Don't repeat code.** If a helper is needed in several places, define it once
  (e.g. `commands/listing.py` for list/pagination/embed helpers,
  `commands/checks.py` for permissions) and reference it.
- **Match the existing style.** `from __future__ import annotations`, type hints
  on public functions, small focused helpers.
- **Scheduled jobs run through `JobGuard`** (`bot/jobs.py`): an error escaping a
  `tasks.loop` stops it until restart. Guard loop bodies and start-up catch-ups.
- **Timed views subclass `ExpiringView`** (`commands/views.py`) so their buttons
  are disabled when the bot stops listening to them.
- **Do not add comments unless they explain non-obvious intent.** Keep comments
  accurate — delete comments that no longer match the code.
- **CRUD vocabulary for commands:** `add`, `remove`, `list`, `view`, `edit`, plus `set` for configuring a single value (a channel, a role, a model). If the user uses the term `delete` instead of `remove`, for example, remind them of the established naming convention.
- No emojis in source files (leave the ones in README.md).

## Database

Tables are created automatically on startup (`create_tables`), which also
additively adds any columns the models declare but existing tables lack, so a
deploy that introduces a column no longer breaks the running schema. Destructive
changes (drops, renames, type changes, data backfills) still require a migration
script in `scripts/`.

Obsolete columns (kept in the schema, no longer read or written; drop them in a
cleanup migration): `weekly_settings.post_hour`, `release_settings.post_hour` and
`biweekly_theme_settings.hour`. They were replaced by
`bot_settings.daily_reset_hour`. `tbr_legends.lines`, `content_hash` and `stale`
are obsolete too, since the first post is read on every count.

## Deployment

Production runs as a systemd service (`bookish-hideaway`). `update.sh` pulls,
installs deps, and restarts the service.
