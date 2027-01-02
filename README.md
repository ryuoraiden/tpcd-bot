# TPCD Bot

Custom bot for the TPCD (Teamer Pest Control Department) Discord server.

**Feature 1: automated daily polls.** Posts one native Discord poll every day at 9:00 AM IST in #daily-polls from a 200-question bank, pings the Poll Ping role, captures results when each poll closes, and posts a weekly recap on Sundays. Zero daily ops required.

**Club member sync.** Anyone holding a TPCD¹..TPCD⁷ club role automatically gets @Club Member, and loses it if they leave all clubs. Reacts instantly to role changes, plus a full reconcile on startup and every 6 hours. `/clubsync` (staff) forces a sync and reports counts.

**Feature 3: giveaways.** Replaces Giveaway Boat: button entry with role requirements (up to 3, all/any logic) and bonus entries for a chosen role, live entrant count, a countdown that updates itself, auto-draw at the deadline with entrants re-validated (left the server or dropped the role = not drawn), reroll that excludes previous winners, and image support. Survives restarts: expired giveaways draw on startup.

**Feature 2: tournaments.** For #tournament-hub, in **solo (1v1), duo (2v2), trio (3v3), or random teams** (sign up solo, get drawn into teams at start) across **single-elimination or round-robin** formats. Proper UI: rendered bracket and standings **images** (Discord-dark theme, seeds, scores, gold winners), button registration (teams register via a name popup + member picker), match announcement cards that ping who's up, score reporting, human result lines, and a gold champion banner. A `/tournament announce` command posts a promo card with a one-click sign-up button (grants the participant role, live count) and a sponsor field.

**Sticky messages.** Persistent per-channel text or embed notices stay at the bottom of active chats, with adjustable message/time repost thresholds. Settings survive restarts, and mentions are rendered without repeatedly pinging users.

**Club overview.** One live message showing all seven TPCD clubs: trophies, entry requirement, open spots, who's online, staff, ranked range and Mega Pig wins, plus a menu to open any club's full roster. Edits itself every 10 minutes (30 without an API key).

**Verification.** Replaces BrawlTools' verification: members link their Brawl Stars account from a panel or with `/verify` and get their club, position, trophy and ranked roles, plus the nickname `TPCD² | name`. Everything follows the game after every club check. A tag is enough to link, unless the account is already linked to someone else or belongs to a club's president or vice president; then the player has to switch to a given profile icon first. The bot remembers that check for an hour, so if Discord drops the message while they're in the game, pressing Verify again carries on with the same icon. Members who haven't linked an account are never touched.

**Levels.** Replaces AmariBot and works the same way, so nobody loses progress: 1 XP per message with an 8 second cooldown, Amari's level curve, and the same stacking level roles (Novice at 1 up to Celestial at 25). `/rank` shows a level card, `/leaderboard normal` ranks everyone with paging, `/leaderboard weekly` ranks this week's XP and resets every Monday at 12 AM with a podium image for the top 5, and staff can copy everyone's XP over from Amari's leaderboard. Level-up messages use TPCD's own texts for reward levels.

**Club logs.** Posts who joined, left, got promoted or demoted, and when a club changes its requirement, type, name or description. Moves between TPCD clubs are linked ("joined from TPCD²"), leavers show how long they stayed, and every message shows the new member count. All clubs can share one channel or each get their own. Every Monday at 12 AM each logged club also gets its weekly trophy progression: every member ranked by trophies gained, with the ones who gained nothing listed separately.

## Setup

1. **Create the bot application** at https://discord.com/developers/applications
   - New Application -> name it `TPCD Bot`
   - Bot tab -> Reset Token -> copy it (this goes in `.env`)
   - Enable the **Server Members Intent** used by greetings, club sync, and giveaway re-validation. Sticky messages do not need the Message Content intent.

2. **Invite it** (replace `CLIENT_ID` with your Application ID):

   ```
   https://discord.com/oauth2/authorize?client_id=CLIENT_ID&scope=bot+applications.commands&permissions=158720
   ```

   Permissions = View Channels, Send Messages, Manage Messages, Embed Links, and Mention Everyone (needed for the role ping).

3. **Configure:**

   ```
   copy .env.example .env
   ```

   Fill in the token plus the IDs (enable Developer Mode in Discord, right-click channel/role/user -> Copy ID). `ADMIN_ROLE_IDS` should be the Captain, 1st Commander, and Manager role IDs, comma-separated.

4. **Install and run:**

   ```
   python -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   .venv\Scripts\python -m bot
   ```

## Commands

All gated to Captain / 1st Commander / Manager (or anyone with Manage Server), replies are ephemeral so the poll channel stays clean:

| Command | What it does |
|---|---|
| `/poll post [force]` | Post the daily poll now. `force` bypasses the once-per-day guard |
| `/poll preview` | See the next queued question, with a reroll button |
| `/poll skip` | Throw out the queued question, pick another |
| `/poll add` | Add a question (options separated by `\|`) |
| `/poll bank` | Unused questions left, per category |
| `/poll history [n]` | Recent polls with winners and vote counts |
| `/poll stats` | Avg votes, tie rate, best categories vs the old 8-11 vote baseline |

### Tournament commands

`/tournament create` and `start`/`report`/`cancel` are staff-gated; `join`/`leave`/`bracket`/`list` are open to everyone.

| Command | What it does |
|---|---|
| `/tournament create name game [size] [format]` | Create an event. `size` = Solo/Duo/Trio or Random Duos/Trios, `format` = Single elimination or Round robin |
| `/tournament join` / `leave` | (Solo) enter or drop, or use the Join/Leave buttons |
| `/tournament register team_name player2 [player3]` | (Team) slash alternative to the Register team button (player3 only for 3v3) |
| `/tournament unregister` | (Team) captain or staff withdraws a team |
| `/tournament start [id]` | Lock registration, random-seed, post the bracket/standings image + opening matchups |
| `/tournament report match winner [score]` | Record a result; in team modes pick any member of the winning team |
| `/tournament bracket [id]` | Current bracket or standings image (ephemeral) |
| `/tournament list` | Recent tournaments, modes, formats, champions |
| `/tournament cancel [id]` | Cancel a tournament |
| `/tournament announce ...` | Post a promo card with a sign-up button (participant role + live count) and sponsor |
| `/tournament schedule date time [title] ...` | Create a native Discord event (auto local-time, reminders, RSVP) and post the link |

### Giveaway commands

`create`, `end`, `reroll`, `cancel`, `entries` are staff-gated; `list` is open.

| Command | What it does |
|---|---|
| `/giveaway create prize duration ...` | Start one. Duration like `1d`, `12h`, `2h30m`. Optional: channel, host, winners, up to 3 required roles (all/any), bonus-entry role + count, image, description |
| `/giveaway end [id]` | End now and draw |
| `/giveaway reroll [id] [winners]` | Draw replacements, excluding previous winners |
| `/giveaway cancel [id]` | Cancel, nobody wins |
| `/giveaway list` | Active giveaways with countdowns |
| `/giveaway entries [id]` | Who entered, with entry weights |

### Club commands

| Command | What it does |
|---|---|
| `/club overview [channel]` | Staff: post the live club overview. Running it again moves it; deleting the message stops it |
| `/clublogs set <channel> [club]` | Staff: post club changes in a channel. Leave out the club to set all of them |
| `/clublogs stop [club]` | Staff: stop logging one club, or all of them |
| `/clublogs show` | Staff: where each club's changes go |
| `/club progress <club> [period]` | Staff: trophies each member gained today, this week or this month (only you see it) |
| `/club inactive [days] [club]` | Staff: members whose trophies haven't moved for that many days (default 5) |
| `/club unlinked [club]` | Staff: how many members of each club have no linked Discord account. Pick a club for the names |
| `/club history <player>` | Staff: when a player joined, left or got promoted in our clubs |
| `/blacklist add <tag> <reason>` / `remove <tag>` / `list` | Staff: players who shouldn't be in the clubs |
| `/blacklist alerts [channel] [role]` | Staff: where to post when a listed player joins a club or links an account, and who to ping. No channel turns it off |
| `/highlights milestones [channel]` | Staff: congratulate members on every 10,000 trophies from 50,000 on, and the first time they reach Legendary, Masters or Pro. Off until set |
| `/highlights winners [channel]` | Staff: every Monday, a podium of the week's biggest trophy pushes. Off until set |
| `/highlights preview` | Staff: see the Monday post with this week's numbers (only you see it) |

Club data comes from the [BrawlTools API](https://brawltools.net/docs). It works without a key (clubs checked every 30 minutes), but a free one in `BRAWLTOOLS_API_KEY` checks every 10 minutes and keeps ranked tiers fresher. Game icons in `bot/data/assets/emojis` belong to Supercell and are used under its [Fan Content Policy](https://supercell.com/en/fan-content-policy/); this project is not affiliated with Supercell.

### Verification commands

| Command | What it does |
|---|---|
| `/verify [tag]` | Link a Brawl Stars account (up to 3 each) |
| `/update [member]` | Update your roles and nickname now. Staff can update someone else |
| `/accounts` | See or unlink your accounts |
| `/find [member] [tag]` | See a member's accounts, or who has a tag |
| `/verification panel [channel]` | Staff: post the message with the Verify, My accounts and Update roles buttons |
| `/verification import` | Staff: bring over everyone who verified with BrawlTools, read from the verify log. Changes nobody's roles |
| `/verification sync <on>` | Staff: automatic updates on or off. Turning them on first shows what would change |
| `/verification link <member> <tag>` / `unlink <tag>` | Staff: link or unlink an account yourself |
| `/verification proof <who>` | Staff: ask for the profile icon check only when it matters (default) or from everyone |
| `/verification status` | Staff: how many are linked, and who still has to verify again |

The trophy role follows current trophies and the ranked role the best rank ever reached. Automatic updates keep a nickname someone chose themselves and only correct its club prefix; `/verify` and `/update` set it to the in-game name. The bot can't rename the server owner or anyone whose role is above its own.

### Player stats

| Command | What it does |
|---|---|
| `/me` | Your stats as an image: trophies, ranked, progress, wins, unlocks and top brawlers. The menu switches to brawlers, recent battles and seasons, and between your linked accounts |
| `/stats [member] [tag]` | The same for another member or any player tag |
| `/compare [member] [other] [tag]` | Two players side by side as an image. With one member or tag, the other one is you |

### Playing together

| Command | What it does |
|---|---|
| `/build <brawler>` | The best build for a brawler, with how good it is in each mode |
| `/events` | Maps now and next with the best brawlers on each. The menu opens a map with its picture and full win rates |
| `/play [goal]` | Which of your own Power 9+ brawlers to play on today's maps, by win rate or to reach the next prestige |
| `/team <mode> [spots] [note] [room] [ping]` | Look for teammates in the Brawl Stars chat. People join with a button, and the room link shows once the team is full. Closes after 2 hours |

`/team` can ping the LFTeammates role once every 12 hours per member. Notes can't contain links, and the room has to be a real Brawl Stars invite.

### About the stats

Whoever ran the command changes the message with the menu; anyone else who uses it gets a private copy. Today and this week count from the same midnight records as `/club progress`. Season history uses a separate BrawlTools allowance (200 requests a day, one or two per player) and is left out when that runs low.

### Level commands

| Command | What it does |
|---|---|
| `/rank [member]` | Level card: level, XP, server rank, weekly rank and weekly XP |
| `/leaderboard normal [page]` | Everyone ranked by XP, 10 a page. Buttons flip pages or jump to you; anyone else who clicks gets their own copy |
| `/leaderboard weekly [page]` | Everyone ranked by XP earned this week |
| `/leaderboard trophies` / `ranked` `[page]` | Brawl Stars: all seven clubs in one ranking, by trophies or by rank |
| `/leaderboard push [period] [page]` | Brawl Stars: most trophies gained today, this week (default) or this month. A menu under each board switches to the others |
| `/xp import` | Staff: copy everyone's XP from AmariBot's leaderboard. Replaces what's stored for those members |
| `/xp winners` | Staff: preview the weekly winners post with the current numbers |
| `/xp weekly <on> [channel]` | Staff: turn the Monday winners post on or off, or move it. The board resets either way |
| `/xp levelups <where> [channel]` | Staff: level-up messages off, where the member chats, or in one channel. Off until set |
| `/xp preview <level>` | Staff: see the level-up message for a level (only you see it) |

Level roles stack and are given on level-up, along with any lower ones the member is missing. The bot needs **Manage Roles** with its role above the level roles. XP only counts in the TPCD server, never for bots, and keeps counting after someone leaves in case they come back.

### Sticky commands

Sticky commands require **Manage Messages**. The default repost speed matches StickyBot: after 5 new messages or, on the next new message, after 15 seconds.

| Command | What it does |
|---|---|
| `/stick message [style] [image] [image_url] [every_messages] [after_seconds]` | Create or replace this channel's plain-text or embed sticky. `image` uploads (or pastes) a picture; `image_url` links one instead. Both need `style:embed`. Type `\n` in `message` for line breaks |
| `/stickstop` / `/stickstart` | Pause or resume this channel's sticky |
| `/stickremove` | Permanently remove this channel's sticky |
| `/stickies` | List all saved stickies in this server |
| `/stickspeed [every_messages] [after_seconds]` | View or change this channel's repost thresholds |

Entrants click **Enter** (click again to leave). Requirement checks happen at click time with a clear "you're missing X" message, and again at draw time so dropping a role or leaving the server disqualifies. The bonus role multiplies chances (e.g. boosters get 2x). `id` defaults to the most recent giveaway.

Elimination pads to the next power of two and gives top seeds first-round byes. Round robin has everyone play everyone, ranked by wins then game differential then head-to-head; the top of the final standings is champion. Seeding is random at start. `id` defaults to the most recent active tournament.

**Team flow (duo/trio):** create with size Duo or Trio → captains hit **Register team** on the post (popup asks the team name, then a member picker sized to the mode) → `/tournament start` → staff `/tournament report` each result with an optional score. Reports post a result line pinging both rosters and re-post the updated bracket/standings; the final drops a champion banner.

**Random teams (scramble):** create with size Random Duos or Random Trios → players hit **Join** individually (no squad needed) → `/tournament start` shuffles everyone into random teams of the chosen size, posts a "teams have been drawn" reveal pinging each new team, then runs exactly like a team event. Needs at least two full teams' worth of players; leftover players are spread across teams as subs so everyone is placed.

**Announcements:** `/tournament announce` takes title, host, schedule, size, and optional best-of, sponsor/prize, min players, coordination channel, and notes. It posts a clean card with a **Join tournament** button that toggles the participant role and keeps a live signed-up count on the embed.

**Scheduling:** `/tournament schedule date time` creates a native Discord Scheduled Event (defaults the name to the active tournament, timezone to Asia/Kolkata). The event shows in each member's local timezone, sends reminders, and tracks who's Interested. The bot also posts the event link with `<t:...>` timestamps (local time + live countdown). Needs the **Manage Events** permission. Optional `ping_participants` notifies the participant role.

## How it behaves

- One poll per day at `POST_TIME` (default 09:00 Asia/Kolkata), native Discord poll, 24h duration, `@Poll Ping` mention — matches the #daily-polls rules
- Never repeats a question: the bank tracks used questions in SQLite, and the 13 polls posted before the bot existed are pre-marked as used
- Avoids posting the same category two days in a row (anti-streak)
- Captures final results ~2 minutes after each poll closes (also catches up on restart if it was offline when a poll ended)
- DMs the owner when fewer than 14 unused questions remain
- Sunday 8 PM IST: weekly recap embed with the week's winners

## Maintenance

- `python -m bot.seed_check` validates the question bank (run after editing `bot/data/question_bank.json`)
- New questions added to the JSON are picked up on next restart; `/poll add` works live
- The SQLite DB lives in `data/tpcd.db` — back it up if you migrate hosts

See [HOSTING.md](HOSTING.md) for running it 24/7 for free.
