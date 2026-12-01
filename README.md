# StrikeWatchBot

A private Telegram bot that **watches your groups and channels and alerts the admin** the moment
something looks like a ban, strike or takedown. It never posts inside the monitored chats.

## What it detects

| Situation | How it is detected | Speed |
|---|---|---|
| Chat deleted / **banned by Telegram** / made private | `getChat` fails ("chat not found", forbidden) twice in a row | ≤ ~2 check cycles |
| **Bot kicked, banned or removed** | `my_chat_member` update + status check | instant |
| Bot **demoted** / restricted / lost "post messages" right (channels) | `my_chat_member` update + status check | instant |
| Public **@username removed or changed** (takedown / hijack sign) | username compared with last snapshot | next cycle |
| Title changed | compared with last snapshot | next cycle |
| **Sudden member drop** (default ≥ 20 % and ≥ 10 people between checks) | `getChatMemberCount` | next cycle |
| Group upgraded to supergroup (new chat id) | migration service message / error | instant |
| Problem fixed | state returns to normal | ✅ "RECOVERED" alert |

Unresolved problems are repeated every `REMINDER_HOURS` (default 6 h).

### Honest limitation
The Telegram **Bot API does not expose "strike" flags** (copyright strike, spam restriction,
scam/fake label, `restriction_reason`). A bot can only see the *consequences* listed above.
To also read those flags you need an MTProto **user account** (Telethon/Pyrogram) as a second
checker - it can be added later as an optional module without changing this one.

## Setup
1. Create the bot in **@BotFather**, copy the token.
2. Get your numeric ID from **@userinfobot** → `ADMIN_ID`.
3. Create a Neon project and copy the **pooled** connection string → `DATABASE_URL`.
4. `cp .env.example .env` and fill in the three values.
5. `python -m venv venv && source venv/bin/activate && pip install -r requirements.txt`
6. `python main.py`, then press **/start** in the bot (alerts are delivered by DM - Telegram
   refuses to DM you until you have started the bot once).

## Adding chats
- **Groups:** add the bot as a member.
- **Channels:** add the bot as an **administrator** (channels only report role changes to admins).
- If **you** add the bot, monitoring starts automatically. If someone else adds it, you get a
  ✅ Monitor / 🙈 Ignore prompt - strangers cannot enrol chats on their own.
- Chats the bot is already in: **➕ Add chat** (forward a message, @username or ID).

## Admin menu
📋 Chats · 🚨 Problems · 📣 Send post · 🏆 Rank · 👑 Ownership · 🔎 Check all now · ➕ Add chat ·
🧾 Recent events · 📊 Status.
Per chat: 🔎 Check now · 🔕 Mute / 🔔 Unmute · 📣 Send a post here · 🗑 Stop monitoring.
Commands: `/start` `/check` `/status` `/cancel`.

### 📣 Send post
Pick one or many destinations (✅ toggles, "Select all"), then send the post to the bot - text,
photo, video, GIF, file, voice, poll, several messages or a whole album. Press **Send now**.
The bot copies your messages (media, captions and formatting are kept, no "forwarded from" label).
Optional 🔕 silent mode. After sending you get a report with per-chat failures and reasons
(for example "bot cannot post here"). Posts sent this way are counted in the post statistics.

### 🏆 Rank
Ranks all chats by **👥 Joins, 🚪 Left, 💬 Posts or 📈 Net growth**. Each row shows **today**
(UTC day), **total** since monitoring began, the **average per day** and the current member count.
Toggle the sort between today and total.

Requirements for accurate numbers:
- **Joins / leaves:** the bot must be an **admin** of the group or channel (Telegram only sends
  member updates to admin bots).
- **Posts in groups:** the bot must be an admin, or privacy mode must be off
  (@BotFather → `/setprivacy` → Disable). Channel posts are seen when the bot is a channel admin.
- Statistics start counting when a chat is added; Telegram gives no history to bots.

### 👑 Ownership
For every chat: the **owner** (creator) with name, @username and ID (tap the name to open the
profile), **monitored since** (date and age), and the **age of the chat**.
- Owners are re-read every 24 h; use **🔄 Refresh owners** for an instant update.
  An **ownership change triggers a ⚠️ alert** (a classic hijack sign).
- Telegram does not give bots a chat's creation date. **🕰 Probe ages** finds the earliest post that
  can still be read (the bot silently forwards early message ids to your private chat, reads the
  original date, and deletes the forward immediately). The chat is *at least* that old. It does not
  work for chats with "restrict saving content", and deleted early posts make the date later than the
  real creation date.
- A chat owned by an anonymous admin may still show the real owner; anonymous status is flagged.

### 💻 Neon usage (compute hours)
Shows how many compute hours your Neon project has used this billing period, the percentage of your
limit, hours left, the reset date and the pace forecast (`/compute` or the 💻 button). It also **DMs you
at 50 / 80 / 90 / 100 %** and when the current pace will exceed the limit.
Setup: create a key in Neon Console → Account settings → API keys, set `NEON_API_KEY` (and
`NEON_PROJECT_ID` only if you have several projects), set `COMPUTE_LIMIT_HOURS` (default 100).
It reads the Neon API (this does not wake the database) and covers the **whole project**, i.e. every
bot sharing that database. Neon calls these numbers indicative: its console is the source of truth.
`compute hours` = CU-hours (1 h awake at 0.25 vCPU = 0.25 h); `active hours` = time awake. Set
`COMPUTE_METRIC=active` if your quota is counted in active hours.

## Settings (optional env vars)
`CHECK_INTERVAL` (default 300 s, min 60) · `DROP_PERCENT` (20) · `REMINDER_HOURS` (6) · `STATS_FLUSH_INTERVAL` (300 s) · `NEON_API_KEY` · `NEON_PROJECT_ID` · `COMPUTE_LIMIT_HOURS` (100) · `COMPUTE_METRIC` (compute).

## Deploy on Railway
Push to GitHub → New Project → Deploy from repo → add `BOT_TOKEN`, `ADMIN_ID`, `DATABASE_URL`.
The `Procfile` runs `python main.py` as a worker. Look for `Starting polling` in the logs and a
"StrikeWatch started" DM.

## Files
```
main.py       engine: bot, dispatcher, polling, shutdown
config.py     env loading / validation
db.py         pool, schema (tables prefixed sw_, auto-migrating), SQL
monitor.py    probing, problem confirmation, owner tracking, alerts, background loop
features.py   admin menu, chat pages, group/channel event handlers (joins, leaves, posts)
panels.py     📣 send post, 🏆 rank, 👑 ownership screens
publisher.py  copies the admin's post to the chosen chats, flood-safe, per-chat error report
stats.py      buffered join/leave/post counters and rankings
ownership.py  chat-age probe
compute.py    Neon compute-hours usage + threshold alerts
ui.py         shared keyboards, pagination, formatting, admin filter
```

## Notes
- One failed check is not an alert: "unreachable" must repeat twice (or be confirmed by an
  instant Telegram update) to avoid false alarms from Telegram hiccups.
- If the bot itself is down, nothing is monitored; you are DM'd on every start and stop.
- With very many chats, raise `CHECK_INTERVAL` (each chat costs 3 light API calls per cycle).
