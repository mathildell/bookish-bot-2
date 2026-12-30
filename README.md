# Bookish Hideaway

Slash-command reference. `[arg]` marks an optional argument.

**Permissions:** **Admin** = Manage Server, **Booster** = has the configured
booster role (`booster_role_id`).

## Booster reacts

Tie an emoji to a booster's name/nickname; the bot then reacts with that emoji
whenever the name is mentioned.

```
/booster react set [emoji:] [user:] [nicknames:] [image:]
```
**Permissions:** Admin (anyone) / Booster (self only)
Create a booster's react registration or change an existing one. Only the
values you pass are replaced; omitted values keep their current setting. An
emoji or an uploaded image is required when creating a registration: the image
is uploaded to the bot's application emojis, while the emoji argument only
accepts emojis from the server.

```
/booster react view [user:]
```
**Permissions:** Everyone
Show a booster's react emoji and matching identifiers.

```
/booster react remove [user:]
```
**Permissions:** Admin (anyone) / Booster (self only)
Remove a booster's react registration.

```
/booster react list
```
**Permissions:** 🔒 Admin
Paginated list of every registered booster react.

***

## Booster roles

An admin links a Discord role to a booster; the booster may then rename and
recolour it.

```
/booster role link user: role:
```
**Permissions:** 🔒 Admin
Link an admin-created role to a booster.

```
/booster role edit [user:] [name:] [color:] [gradient:] [emoji:] [image:]
```
**Permissions:** Admin (anyone) / Booster (self only)
Change a linked role's name, colour, gradient, or emoji/image icon.

```
/booster role remove user:
```
**Permissions:** 🔒 Admin
Delete a booster's role and remove the link.

```
/booster role sync
```
**Permissions:** 🔒 Admin
Check for boosters who stopped boosting, unlink them, and notify the updates
channel.

```
/booster role list
```
**Permissions:** 🔒 Admin
Paginated list of every linked booster role.

***

## Levels

Members earn XP from messages; each level grants the configured reward role.
When a member levels up, the bot posts a congratulations message in the channel
where it happened (or where the admin ran `/xp add`). Removing XP never posts a
message. XP is also tracked weekly (Monday to Sunday): `/xp leaderboard` can
switch between all-time and weekly, and the bot posts the weekly top-10 on
Mondays at the daily reset, when the totals roll over for the next week.

```
/xp level [user:]
```
**Permissions:** Everyone
Show a member's level progress, rank, and reward role.

```
/xp leaderboard
```
**Permissions:** Everyone
XP leaderboard with buttons to switch between all-time and the current week
(Monday to Sunday).

```
/xp weekly channel:
```
**Permissions:** 🔒 Admin
Set the channel where the weekly XP leaderboard is posted on Mondays at the daily
reset.

```
/xp add user: amount:
```
**Permissions:** 🔒 Admin
Add XP to a member.

```
/xp remove user: amount:
```
**Permissions:** 🔒 Admin
Remove XP from a member.

```
/xp freeze user:
```
**Permissions:** 🔒 Admin
Stop a member earning XP from messages.

```
/xp unfreeze user:
```
**Permissions:** 🔒 Admin
Let a frozen member earn XP from messages again.

```
/xp rewards set level: role:
```
**Permissions:** 🔒 Admin
Set (or edit) the reward role granted at a level.

```
/xp rewards remove level:
```
**Permissions:** 🔒 Admin
Remove the reward role configured for a level.

```
/xp rewards list
```
**Permissions:** 🔒 Admin
Show every level and its reward role, with the role's icon (uploaded as an application emoji) next to it.

```
/xp rewards resync
```
**Permissions:** 🔒 Admin
Reapply reward roles so they match every member's current level.

```
/xp boosts set percent: [role:] [channel:]
```
**Permissions:** 🔒 Admin
Give extra XP to a role or channel/thread (threads inherit boosts from their parent channel). Additive across roles and channels. Percentage must be between 1 and 500.

```
/xp boosts remove [role:] [channel:]
```
**Permissions:** 🔒 Admin
Remove an XP boost from a role or channel/thread.

```
/xp boosts list
```
**Permissions:** 🔒 Admin
List configured XP boosts.

***

## Book reviews

Members link their Goodreads profile. Every 30 minutes the bot reads the
profile's recent updates (spaced out between members), and for each new review
it fetches the review page with a dedicated dummy Goodreads account to get the
full text, precise rating, shelves/tags and cover. Each review is posted at most
once per cooldown window (`review_repost_cooldown_days`, default 24 hours);
reviews already on the profile when it is linked are never posted. Spoilers stay hidden and are shown as `(view spoiler)`. The embed footer
reads `<name>’s shelf`, or `<name>’s bookshelf: <tags>`, prefixed with a star
when a tag is an ARC.

Set the browser `Cookie` header of a dedicated (dummy) Goodreads account with
`/settings edit` (`Goodreads session cookie`). It is stored in the bot database
and never shown by `/settings list`. When the cookie expires, new reviews are
held and the admins' updates channel is notified once a day; paste a fresh
`Cookie` header to resume. Without a cookie nothing is posted at all: new
reviews are held until one is set, and the admins' updates channel is notified
once a day.

Upgrading from the retired RSS feeds? Run
`.venv/bin/python scripts/migrate_review_profiles.py` once; it normalizes saved
feeds to profile URLs and resets each tracking window so old reviews are not
posted as a backlog.

```
/reviews feed add url: [user:]
```
**Permissions:** Admin (anyone) / Everyone (self only)
Link a member's Goodreads profile (legacy `list_rss` URLs are accepted and
normalized).

```
/reviews feed remove [user:]
```
**Permissions:** Admin (anyone) / Everyone (self only)
Unlink a member's Goodreads profile.

```
/reviews feed list
```
**Permissions:** 🔒 Admin
Paginated list of every registered Goodreads profile.

```
/reviews channel set channel:
```
**Permissions:** 🔒 Admin
Set the channel where review updates are posted.

```
/reviews repost entry: [user:]
```
**Permissions:** 🔒 Admin
Force the bot to repost a review immediately, even if the profile update has
not changed. The review must still be in the profile's recent updates.

***

## Book releases

Members track upcoming books from Goodreads or NetGalley. The bot scrapes the
book page for its title, authors, release date, cover, blurb and tags. The
first day of each month it posts an overview of everything releasing that
month, and every day it announces the books releasing that day, pinging the
people who added them and the configured role. Set the channel with
`/releases channel set`.

```
/releases add url:
```
**Permissions:** Everyone
Add an upcoming book from its Goodreads or NetGalley URL. The release date must
be in the future, and the book must not already be tracked. Each book gets a
short unique handle (the title's first two words, then three, then a random
suffix) shown as its id.

```
/releases update url: [book:]
```
**Permissions:** Everyone
Re-scrape a tracked book and show a before/after preview with a confirm button.
`book` accepts the numeric id or the handle, and is only needed when the title
changed and the URL no longer matches the stored book.

```
/releases search keyword:
```
**Permissions:** Everyone
Search tracked books by title or author, or pass a member mention/id to list all
the books that member added. Text matching ignores case and punctuation, so
`KJ Charles` also finds `K. J. Charles`. Releases that have already been
announced are left out. Matches are listed (paginated when there are many); if
nothing matches, the bot says so and explains how to add it.

```
/releases list
```
**Permissions:** Everyone
Paginated list of upcoming releases, with prev/next buttons and a "jump to
month" dropdown covering the next year.

```
/releases remove book:
```
**Permissions:** 🔒 Admin
Remove a tracked book by its numeric id or handle.

```
/releases channel set channel:
```
**Permissions:** 🔒 Admin
Set the channel where release announcements are posted.

```
/releases role set role:
```
**Permissions:** 🔒 Admin
Set the role pinged with release announcements.

```
/releases force daily
```
**Permissions:** 🔒 Admin
Post today's release announcement right now, even for books already announced.

```
/releases force monthly
```
**Permissions:** 🔒 Admin
Post this month's release overview right now, even if it was already posted,
without changing the scheduled post for the month.

***

## Introductions

Admins configure an intro channel and the questions for the intro form. A
sticky message in the channel holds a button members use to post (or edit)
their introduction. A member can have a single introduction; editing updates
the existing post. The embed is titled with the member's display name, uses
their avatar as a thumbnail, and shows one field per question; each post has a
Refresh button anyone can use to re-render it, and a Delete button its author
can use (after an ephemeral confirmation) to remove it. Configure the channel to
be read-only for members so only the bot can post there.

```
/intro channel set channel:
```
**Permissions:** 🔒 Admin
Set the channel where introductions are posted and post the sticky message.

```
/intro sticky
```
**Permissions:** 🔒 Admin
Delete and repost the sticky introduction message.

```
/intro questions add content: [placeholder:] [active:]
```
**Permissions:** 🔒 Admin
Add a question to the intro form.

```
/intro questions list
```
**Permissions:** 🔒 Admin
List and manage the questions: select one to edit, toggle it active, reorder it,
or remove it. Only the first 5 active questions are shown in the form.

***

## Ticketing

Admins configure a read-only ticketing channel and the admin role notified
about new tickets. The bot posts a single panel message there; its button opens
a private thread named after the member and their ticket number. The bot pins a
message in the thread that pings the opener and the admin role. The opener or a
ticket admin can close the ticket with the button or `/tickets close`; closing
locks and archives the thread, renames it with a `[Resolved]` prefix, and posts
a summary in the bot updates channel. A Reopen button stays available for two
hours; after that it is removed, though admins can still reopen with
`/tickets reopen`. Keep the panel channel read-only for messages but allow
members to send messages in threads, or tickets will not be writable.

```
/tickets channel set channel:
```
**Permissions:** 🔒 Admin
Set the read-only ticketing channel and post the panel message.

```
/tickets role set role:
```
**Permissions:** 🔒 Admin
Set the role pinged in every new ticket. Its members need Manage Threads to see
private tickets.

```
/tickets close
```
**Permissions:** Opener / ticket admin
Close the ticket in the current thread.

```
/tickets reopen
```
**Permissions:** 🔒 Admin
Reopen the ticket in the current thread.

***

## Streaks

Members register a daily reading goal (amount, unit and timezone), log their
progress each day, and keep a streak alive. Missing a day closes the streak; a
closed streak can be repaired with a rescue (a normal one within 24 hours, then
a golden one for a few more days). Every five logged days completes a level:
it pays XP into the normal level system, grants a rescue and produces a coupon
image showing the member's display name, the finished level, the date and the
XP earned. Every fifty levels
also grants a golden rescue, and every 365 days celebrates with a channel post,
double XP for that window and a golden rescue. XP is binary per day — a day
either reached the goal or it did not — and the payout starts at 200 XP for the
first level, grows more slowly each level and plateaus at 2500 XP from level 30
onwards. Streak commands belong to the channel set with `/streak channel set`
(reminders are posted there too). Daily logs are purged after the configured
retention window (`purge_streak_logs`, default 90 days); the streak's totals and
rank are kept.

```
/streak register amount: unit: timezone:
```
**Permissions:** Everyone
Register a daily goal (first time only). `timezone` is searchable — start
typing a city. Pick a reminder schedule from the buttons: ❌ none, 🕑 a custom
hour (1 AM–10 PM your time), 🌙 a last-chance ping an hour before midnight, or
2️⃣ both. If you already have a goal, use `/streak edit` instead.

```
/streak edit
```
**Permissions:** Everyone
Change an existing goal: amount & unit, timezone, or reminders. Each choice
opens its own form; your streak and progress are left untouched.

```
/streak log amount:
```
**Permissions:** Everyone
Log today's reading. `amount` takes an absolute value (`30`) or an adjustment
to today's entry (`+10`, `-5`). Logging again the same day overwrites it. If the
streak had already closed, a fresh one starts and a repair button is offered.

```
/streak today
```
**Permissions:** Everyone
Reports whether you have logged today, with what you logged and when. If you
have not logged and it is past 5 PM your time, it also reminds you when the
streak closes.

```
/streak view [user:]
```
**Permissions:** Everyone
Show a streak: the five-day visual, timezone, reminders, goal, start date,
rescues, closing time, whether today is logged, level, coupons and XP. Your own
streak shows an **Edit this streak** button plus a repair button when it can be
rescued.

```
/streak leaderboard
```
**Permissions:** Everyone
Top ten streaks, with buttons to switch between 🏅 ongoing and 🏆 all time.

```
/streak channel set channel:
```
**Permissions:** 🔒 Admin
Set the channel for streak commands and reminders.

```
/streak admin log user: amount: [date:]
```
**Permissions:** 🔒 Admin
Backfill a daily log (defaults to today; `date` is `YYYY-MM-DD`) and adjust or
reopen the streak accordingly.

```
/streak admin dryrun state:
```
**Permissions:** 🔒 Admin
Turn XP gain from streaks `on` or `off`. While off, streaks, levels and rescues
still progress, but members earn no XP — the log and view show what they would
have earned and note that it did not reach their pool.

***

## Reminders

Set one-off or recurring reminders; when one fires, the bot pings you in the
channel where the reminder was created. Every fire comes with **Mark completed**
and **Snooze** buttons usable only by the reminder's owner and, when the
reminder pings a role, members with that role; they disappear after two hours.
Completing strikes the reminder title through and closes the buttons early.
Snoozing opens a private popup to choose an amount (1–30) and minutes,
hours or days, and deletes the original post; the reminder is then reposted
when the snooze runs out, with `Snoozed: ` added to its title
(snoozes survive bot restarts). Reminders missed while the bot was offline post
if they are at most 24 hours late.

A reminder is a message and a schedule written in plain words. The bot's local
AI model reads the phrase into a structured schedule (so it needs the chatbot
switched on); the bot itself then validates it and does all the date maths. The
confirmation shows the schedule, the next run and the timezone it understood, so
a misreading is easy to spot and fix with `/reminder edit`. Examples:

- one-off: `next saturday at 3pm Berlin time`, `tomorrow at 9am`, `in 45 minutes`,
  `in 3 days at 2pm`, `december 24th at 6pm`, `2027-03-04 at 7am`
- daily and every few days: `every day at 8:30pm`, `every 3 days at 9am`
- weekly: `every monday at 9am`, `every weekday at 8:30am`, `every weekend`,
  `mondays and thursdays at 6pm`, `every two weeks on saturday at 10am`
- monthly: `on the 15th of every month`, `3 days before the end of the month`,
  `the last day of the month`, `the first monday of every month at noon`,
  `every 3 months on the 1st at 10am`
- yearly: `every year on march 4th`
- every few hours: `every 2 hours`, `every 45 minutes`

Times can include minutes; with no time the reminder fires at 9:00 AM. The
timezone is the `timezone` option if given, else one named in the schedule,
else your streak timezone (or UTC). Rolling reminders ("every 2 hours") run
from 30 minutes up to a week. Not supported: several weekdays combined with
"every N weeks", "every N years", or end dates. The poll runs every five minutes, so
reminders can post a few minutes after their time.

```
/reminder add message: schedule: [timezone:] [channel:] [role:]
```
**Permissions:** Everyone (own channel only) / 🔒 Admin (another channel or role)
Create a reminder in the current channel.

```
/reminder edit reminder: [message:] [schedule:] [timezone:] [channel:] [role:]
```
**Permissions:** Admin (anyone) / Members (self only)
Change a reminder; giving a schedule or timezone reschedules it from the moment
of the edit. `channel` and `role` are admin-only.

```
/reminder remove reminder:
```
**Permissions:** Admin (anyone) / Members (self only)
Delete one of your reminders.

```
/reminder list [user:]
```
**Permissions:** Everyone (own reminders) / 🔒 Admin (everyone's, or another
member's)
List reminders with their schedules and next run times. Without `user`, admins
see every reminder in the server and members see their own; `user` is
admin-only.

***

## Birthdays

Members register a yearless birthday and optionally a timezone. At local
midnight the bot pings the birthday member and posts an embed with their name as
the author, a random title, a random description and image, and a **5000 XP**
gift paid through the normal leveling system. The timezone defaults to the
member's streak timezone, then UTC, and is fixed when the birthday is saved.
February 29 is celebrated on February 28 in non-leap years. If the bot was
offline at midnight, it catches up later the same local day.

Admins maintain separate pools of messages and images, optionally linked to one
member so that their celebration uses personal content instead of a random
generic entry. Messages may include `%{mention}` to ping the birthday member.
Both pools open in one paginated view with **Messages** and **Images** buttons
and optional user/text filters.

```
/birthday set date: [timezone:] [user:]
```
**Permissions:** Everyone (self) / 🔒 Admin (another member)
Set a birthday. The date option autocompletes from January 1 to December 31.

```
/birthday remove [user:]
```
**Permissions:** Everyone (self) / 🔒 Admin (another member)
Remove a birthday.

```
/birthday list
```
**Permissions:** Everyone
List every birthday in the server, soonest first, with the next occurrence as
a Discord relative timestamp.

```
/birthday channel set channel:
```
**Permissions:** 🔒 Admin
Set where birthday announcements are posted.

```
/birthday role set role:
/birthday role remove
```
**Permissions:** 🔒 Admin
Give a role to birthday members for the day, or stop giving one.

```
/birthday content add content: [user:]
/birthday content edit id: content: [user:]
/birthday content remove id:
/birthday content list [user:] [search:]
```
**Permissions:** 🔒 Admin
Manage birthday descriptions and image URLs. `user` restricts an entry to one
member. The list commands open the same view; its buttons switch between
messages and images while keeping the filters.

```
/birthday force user:
```
**Permissions:** 🔒 Admin
Post a member's celebration immediately. This is a full celebration: it pays
the XP and grants the birthday role once for the member's current local day.

***

## Admin tools

Fun tools for admins.

```
/bot say channel: message: [reply_to:]
/bot edit link: content:
/bot react link: emoji:
```
**Permissions:** 🔒 Admin
`say` posts a message as the bot in a channel or thread. Emojis (custom and
default) are supported; `reply_to` takes a message id or jump link to reply to,
pinging its author. Slash options are single-line, so type `\n` to add a line
break.

`edit` replaces the text of a message the bot sent, at the given jump `link`,
with `content`, keeping its embeds, attachments and buttons untouched.

`react` makes the bot add `emoji` (custom or default) as a reaction to the
message at the given jump `link` (right-click a message → Copy Message Link).

## Bi-weekly themes

```
/biweekly-theme cards search keyword:
/biweekly-theme cards suggest prompt: [description:]
```
**Permissions:** Everyone
Search the deck of theme cards, or suggest a new one. Suggestions are posted to
the admins' updates channel, where admins approve or refuse them.

```
/biweekly-theme channel set channel:
/biweekly-theme role set role:
/biweekly-theme schedule set day:
/biweekly-theme emoji set emoji:
/biweekly-theme dryrun [channel:]
/biweekly-theme toggle
/biweekly-theme force [card:]
/biweekly-theme status
/biweekly-theme cards add title: [description:]
/biweekly-theme cards edit card: [title:] [description:]
/biweekly-theme cards remove card:
/biweekly-theme cards list
```
**Permissions:** 🔒 Admin

A theme is drawn at random from an admin-maintained deck and posted every two
weeks in the configured channel. The scheduled weekday is the theme's start day:
the bot announces the new theme when that day begins at the daily reset (the XP
payout happens at the reset and the card follows ten minutes later). The post
pings an optional role. The card's prompt (and optional description) is rendered
in white onto the shared image template with the theme period, which runs from
the start day through the following 13 days, and the image is attached
directly to the message. Once a card has been posted it
is retired until every card in the deck has been sent, at which point the deck
resets and cards can be posted again. If the bot is offline when a scheduled run
is due it is skipped (admins can post one manually with `/biweekly-theme force`),
and a manual post consumes a card without changing the schedule marker. Card
titles are deduplicated without case, accents or extra whitespace. Commands
accept a card by its numeric id or by selecting it from the autocomplete list.

**Submission rewards:** an admin reacts (default ⭐, change it with
`/biweekly-theme emoji set`; the bot reacting via `/bot react` counts too) to each member's submission message in the theme
channel. Before the next card is posted, every marked author receives 1000 XP in
one summary, the roulette picks a winner who gets 1000 XP more, and the new card
follows 10 minutes later. Progress is saved, so a restart resumes the run
without paying twice. `/biweekly-theme dryrun [channel:]` previews the whole
process for the ongoing card in any channel, without paying XP, pinging anyone
or posting a card.

If the image cannot be rendered, admins are notified once in the
updates channel and that run is skipped; there is no fallback image.

## Monthly TBR

Members keep a monthly "to be read" list in their own thread of a TBR forum. New
threads get a pinned welcome message once their first post is in: a copy of the
message chosen with `/tbr welcome set` (its text and embeds, read fresh each
time so edits apply), or a built-in text while none is set (`message: none` goes
back to it). A list counts when the thread owner posts it with the month, in
full or abbreviated, in a heading (a line starting with `#`, `##` or `###` and a
space, for example `## March`; no other wording is required) between 7 days
before the 1st and the configured number of days after it (default 7). Only the
first list of a month counts; the bot pins it in the thread (unpinning it if
tracking moves or stops, and once its month is tallied) and reacts to it (`/tbr
emoji set kind: tracking`, which also moves the reaction on lists already
tracked; `emoji: none` restores the default), and if it is deleted the next
qualifying message takes over. A tracked list edited to lose its month heading
is dropped for the next qualifying one, if any, and taken back if a later edit
restores the heading (lists an admin tracked without a heading are exempt).
Other edits are not watched for new headings. A tracked list that is edited past
the length limit gets the long-list warning (again only if it was shortened
below the limit in between). The warning has a Dismiss button that only the
thread owner can use to delete it. While the list is over the limit it also
carries a ⚠️ reaction, removed once an edit brings it back under.

The masterpost thread holds a pinned participant list per month, titled with the
month's emoji (`/tbr emoji set kind: participants`, 📚 while unset). It is
redrawn whenever participants or the emoji change, and hourly. Each
participant's entry links to their tracked list message. A month's list is first
posted once the month has started and every earlier month has been tallied (an
unpublished review holds it back); lists are tracked and marked in the meantime.
When a month's results are published its list stays in the thread but is
unpinned. Two days before the end of the month the bot pings the participants
there, with an embed showing each one's list and how many books it currently
counts as read and partly read (nothing is stored or paid). At the daily reset on the
1st every list is counted: a finished book is worth 1
point, a partly read one (a DNF, or `Made progress`, `Progressed`) 0.5, anything
else 0 (`In progress` and `Progressing` stay unscored). The bot splits each post into lines and
reads it through its legend. A line holding one emoji or symbol (or several
joined by `/` at its start, as in `A / B Currently Reading/Listening`)
and nothing but status wording, bracketed remarks aside (`FINISHED`, `DNF`, `Currently reading`, `To be
read`, `Not started`, `Paused` and the like; also several entries on one line
separated by `|` or `,`) defines that symbol. A line takes the status of the
first explained symbol saying it was read or partly read, then one saying it is
being read, then one saying it is not started, otherwise of the `tag` it ends with
(for example `` `IN PROGRESS` ``) or the heading it sits under (for example
`Done`, or a label such as `Want to read:`, or a legend entry like `EMOJI
Reading` above plain titles), otherwise it is not started. A rated book (stars
after the title) that nothing else marks has been read. A line struck through
from start to end (`~~title~~`, every word, emoji aside) is a partial read only if
no emoji, `tag`, heading or rating says otherwise; a partly struck line is not. The wording the bot knows is the `STATUS_WORDS` table in
`bot/services/tbr_reader.py`. Without a legend, a marker that says its meaning
by itself is taken at face value: a check mark, or an emoji named with that
wording (`:read:`, `:done:`, `:dnf:`, `:to_read:`; `:dnf:` is a partial read). A legend always overrides
it. Markers still unexplained (ratings, decoration, a `:book:`) are put to the
chatbot's utility model, only when there are any; it judges them by their name
and example lines, and a marker whose name says nothing about reading
(`:giggle:`) means nothing. What the model decides is the weakest evidence: the
legend, tags, check marks and names, and the heading a line sits under, all
win over it. This needs the chatbot toggle on: while it is off or
the model is unreachable such a list could not be read and needs Adjust or
Re-read in the review. Each model request may take up to five minutes, and its
thinking mode is off. Legend lines, headings,
goal lines such as `6/15 books`, links, `-#` notes and lines ending in a full
stop are not counted as books. Lines are grouped into blocks (runs between blank
lines and headings): a plain line among lines that start with an emoji, symbol
or bullet is a caption or remark (for example `December TBR`, or an italic
note), and so is a lone plain paragraph standing apart from the lists. A list
written entirely in plain lines keeps every line. A book that lacks the emoji
its neighbours start with is therefore skipped, so review the counts. The
legend in the first post of a member's thread is read every time their list is
counted, and applies wherever the list does not explain a symbol itself; the
list's own legend wins. It only counts if it gives at least two different
statuses. The last legend read is saved and used if the post is deleted or no
longer has one, and is forgotten when the member leaves. Every participant
earns 1000 XP for taking part, plus the maximum completion XP (`/tbr xp set`,
default 500) times their share of points. Nothing is paid at that point: a
review listing every list's counts and the XP it would earn is posted in the
bot updates channel. Admins can correct a member's counts (Adjust) or have a
list read again (Re-read); a list that could not be read (model down or chatbot
off while it has markers to decode) needs one of the two. Publish then pays the
XP. A leaderboard of everyone, laid out like the XP leaderboard with the level
progress earned, is posted in the masterpost. Members whose XP is frozen
receive nothing; their XP is shown struck out with an ice cube. Members who
leave, or whose thread is deleted, are dropped from unfinished months. While a
month is under review, deleting a list or changing its heading no longer stops
its tracking.

```
/tbr channel set forum:
/tbr masterpost set thread:
/tbr welcome set message:
/tbr role set role:
/tbr emoji set kind: emoji: [emoji2:] [month:]
/tbr xp set amount:
/tbr window set days:
/tbr limit set characters:
/tbr view
/tbr planning set member: message: [month:]
/tbr planning remove member: [month:]
/tbr planning list [month:]
/tbr dryrun [message:] [month:] [user:]
```
**Permissions:** 🔒 Admin

`planning set` tracks a specific message (for example after a mistyped heading),
`dryrun` privately previews a message as it would be posted (`message`: the
results (default: the admin review as it would be posted, then the leaderboard
and any list that could not be read), participant list, reminder, welcome or
long list warning), without paying, pinging or posting, and `limit` sets the
list length above which the owner is warned it may be cut off (default 3000
characters). `month` is a month name or `YYYY-MM`. With `user`, the results preview reads only that member's list, to check it is understood.

## Settings

View and edit the bot's runtime settings.

```
/settings list
/settings edit key: value:
```
**Permissions:** 🔒 Admin
`list` shows the current values. `edit` parses `value` according to the chosen
`key` (days, an hour, a channel, a URL, a message link or a hex colour); pass
`none` to clear the optional ones.

```
/settings edit key: purge_book_releases value: 30
/settings edit key: purge_streak_logs value: 90
/settings edit key: review_repost_cooldown_days value: 1
/settings edit key: daily_reset_hour value: 22
/settings edit key: bot_updates_channel_id value: <#123456789012345678>
/settings edit key: transparent_embed_image value: https://example.com/bg.png
/settings edit key: default_embed_color value: "#97A97C"
/settings edit key: buddy_read_channel_id value: <#123456789012345678>
/settings edit key: gen_chat_channel_id value: <#1509577088137691261>
/settings edit key: buddy_read_message_link value: https://discord.com/channels/1/222/333
/settings edit key: admin_test_channel_id value: <#123456789012345678>
/settings edit key: coupon_fallback_image value: https://example.com/fallback.gif
/settings edit key: goodreads_session_cookie value: "Cookie: ..."
```
- `purge_book_releases` — how many days a released book is kept before it is
  purged (default 30).
- `purge_streak_logs` — how many days a streak's daily log is kept before it is
  purged (default 90; streak totals persist).
- `review_repost_cooldown_days` — how many days must pass before an edited review
  can be reposted (default 1).
- `daily_reset_hour` — the hour (0–23 UTC, default 6) at which
  every bot day starts. The weekly XP totals roll over, the monthly release
  overview is posted and the bi-weekly theme's XP is paid at that moment (the
  theme card follows ten minutes later); the day's release announcements follow
  an hour after it.
- `bot_updates_channel_id` — channel notified about upkeep events (streak
  closures, unlinked boosters).
- `transparent_embed_image` — publicly reachable image used as a transparent
  embed background.
- `default_embed_color` — default colour applied to every embed the bot sends.
- `buddy_read_channel_id` — forum channel where new threads get the reference
  message reposted and pinned.
- `gen_chat_channel_id` — channel where birthday announcements point members to
  send happy wishes.
- `buddy_read_message_link` — jump link to the message reposted into new forum
  threads (right-click the message → Copy Message Link).
- `admin_test_channel_id` — channel where channel-locked commands (like
  `/streak`) work regardless of their configured channel.
- `coupon_fallback_image` — image shown on a streak coupon when it cannot be
  rendered or uploaded (defaults to a GIF).
- `goodreads_session_cookie` — the Goodreads `Cookie` header used to enrich
  reviews. It is only ever shown as set/none, and `none` clears it so new
  reviews are held until a fresh one is pasted.

## Chatbot

```
/chat message:
```
**Permissions:** Everyone
Chat with the bot. It also answers when it is mentioned in a message; an empty
mention gets a prompt to actually say something.

```
/chatbot settings
/chatbot toggle state:
/chatbot model set model: kind:
/chatbot prompt list
/chatbot prompt set type: content:
/chatbot userinfo set user: content:
/chatbot userinfo list
```
**Permissions:** 🔒 Admin
Configure the chatbot: turn its AI replies on or off with `toggle on|off` (while off, members get "AI is turned off, try again later!" without Ollama being contacted), pick the chat model (used for replies, with the persona) and the utility model (no persona, used for e.g. reminders; follows the chat model until set) with `model set kind:chat|utility`, set persona/name/biography instructions, and manage member bios used for chat context. `settings` shows whether AI is on, both models in use (and whether the model server is reachable), the chat limits, which prompts are customised and how many bios exist; `prompt list` shows the current persona and prompt overrides.

***

## Utility

```
/ping
```
**Permissions:** Everyone
Check that the bot is awake; replies with the round-trip latency.

```
/randomize items:
```
**Permissions:** Everyone
Pick a random item from a comma-separated list (duplicates are weighted); the
reply shows `Result: **<item>**`. Use the Reroll button to spin again for two
hours.
