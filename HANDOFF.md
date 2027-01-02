# TPCD Bot — Handoff Context

> Portable context doc for any Claude instance working on this project. Written 2026-07-04, day of initial build + deploy. Read alongside the owner's "TPCD Full Context Document" (server strategy, channel rules, audit findings) if available.

## What this is

Custom Discord bot for the TPCD (Teamer Pest Control Department) server, a ~500 member multi-club Brawl Stars anti-teaming community owned by Mohammed Hani (B25 CSE, NITC). First shipped feature: fully automated daily polls for the #daily-polls channel, built because engagement there was dying (4-27 votes per poll, 50% tie rate, one member complaining they carried the channel alone).

- Code: `D:\Projects\TPCD Discord Bot` (Windows dev machine). Repo: **https://github.com/ryuoraiden/tpcd-bot** (public; infra specifics like the server IP live only in the untracked `OPS.md`, keep them out of tracked files)
- Bot account: **TPCD Bot#6680**, application id `1522683008652411041`
- Server: TPCD, guild id `1265581954049380394`; poll channel id `1399995153850306640`
- Production: Oracle Cloud Always Free VM shared with the owner's NITC Bot (separate project, `D:/Projects/NITC Discord Bot`, repo ryuoraiden/nitc-bot)

## Architecture

Python 3.14 locally / 3.12 on server, discord.py 2.7, aiosqlite, APScheduler, python-dotenv. Stack deliberately mirrors NITC Bot so modules stay shareable and both bots share one host.

```
bot/
├── __main__.py         # entry: python -m bot; loads cogs, seeds bank, syncs commands
├── config.py           # frozen dataclass from .env; config.validate() gives friendly errors
├── checks.py           # shared is_staff() / staff_only() gate (owner + roles + Manage Server)
├── db.py               # Database class: aiosqlite, schema, all queries (polls + tournaments)
├── seed_check.py       # offline bank validator: python -m bot.seed_check (stdlib only)
├── tournament.py       # PURE single-elim bracket logic (seeding, byes, match tree); no DB/Discord
├── cogs/
│   ├── daily_polls.py  # DailyPolls cog: APScheduler jobs, posting, results capture, recap
│   ├── poll_admin.py   # PollAdmin cog: /poll command group
│   └── tournaments.py  # Tournaments cog: /tournament group + persistent Join/Leave view
└── data/
    └── question_bank.json  # 200 questions + 13 pre_used historical, seeded into SQLite
data/tpcd.db            # SQLite (gitignored); THE SERVER COPY IS AUTHORITATIVE
.env                    # token + IDs (gitignored); .env.example is the template
```

SQLite schema (all `CREATE TABLE IF NOT EXISTS`, so schema changes auto-migrate on restart):
- `questions`, `polls`, `kv` — daily poll feature (as before)
- `tournaments` (id, name, game, format, status[open/running/finished/cancelled], guild_id, channel_id, message_id, created_by, bracket_size, rounds, winner_user_id)
- `participants` (tournament_id, user_id, display_name, seed) UNIQUE(tournament_id, user_id)
- `matches` (tournament_id, match_no, round, pos, p1_user_id, p2_user_id, winner_user_id, status[pending/ready/done], next_match_no, next_slot)

## How the daily poll works

1. APScheduler cron fires daily at 9:00 AM Asia/Kolkata (owner's chosen time)
2. Picks a random unused question, avoiding the categories of the last 2 polls (anti-streak); a "queued" question in `kv` lets `/poll preview`/`skip`/reroll control what posts next
3. Posts a native `discord.Poll` (24h duration, per channel rules) with `<@&poll_ping_role>` mention
4. Marks question used, records the poll row, sets `last_post_date` (dedupe guard so restarts can't double-post the same day)
5. A DateTrigger job fires ~2 min after the poll closes and stores final vote counts + winner (ties stored as winner=NULL, tie rate is a tracked stat). On startup, a sweep finalizes anything that closed while offline and reschedules pending captures
6. Sunday 8 PM IST: recap embed of the week's winners, nudges Poll Ping role signup
7. Below 14 unused questions: DMs the owner

Slash commands (`/poll post|preview|skip|add|bank|history|stats`), all ephemeral, gated to owner id + `ADMIN_ROLE_IDS` + anyone with Manage Server.

## How tournaments work (Feature 2, shipped 2026-07-04)

Single elimination for #tournament-hub, in two modes: **solo (1v1)** and **team (3v3, for Brawl Stars)**. `tournaments.mode` = 'solo'/'team', `team_size` = 1/3.

Core concept: the bracket runs over **entrant ids**. In solo an entrant is a user (entrant id = user_id); in team an entrant is a team (entrant id = team id). `matches.p1_user_id/p2_user_id/winner_user_id` therefore hold entrant ids, not always user ids — the column names are legacy. Cog helpers `names_map(t)` (entrant id -> display name) and `entrant_member_ids(t, id)` (entrant -> list of user ids for pinging) hide the difference.

Solo: `/tournament create` (mode Solo) posts an embed with persistent Join/Leave buttons (one `RegistrationView` with static custom_ids handles every open tournament; re-registered via `bot.add_view` in cog_load so buttons survive restarts — callback resolves the tournament from the message id).

Team: `/tournament create` (mode Team) posts an embed with no buttons. A captain runs `/tournament register team_name player2 player3` (caller = captain = player1); it validates 3 distinct non-bot users, none already registered, then creates a `teams` row + 3 `participants` rows carrying `team_id`/`is_captain`. `/tournament unregister` (captain or staff) removes a team.

`/tournament start` random-seeds the entrants (teams or players), calls `build_bracket` in `bot/tournament.py`, persists matches, auto-advances round-1 byes. Byes: entrant count pads to next power of two; `seed_positions` guarantees byes face top seeds and never each other.

`/tournament report match winner`: in team mode `winner` is any member of the winning team (resolved via `team_of_user`); sets the winning entrant, fills the next match slot (-> `ready` when both slots set), up to the final which sets champion + announces. **After every report it pings the whole match**: `AllowedMentions(users=True)`, congrats to the winning roster, respect to the losing roster (full 3-man pings in team mode).

Staff-gated: create/start/report/cancel/(register is open, unregister captain-or-staff). Open: join/leave/register/bracket/list. `tournament.py` is pure and covered by offline sims: solo 2-32 players and team 2-16 teams, each checking every match resolves, ping rosters are correct, and the top seed wins when the better seed always wins. DB migration (ADD COLUMN, tested idempotent + against a pre-existing DB) runs in `db.connect()`.

### Club overview (2026-12-08, first BrawlTools replacement)

- `bot/clubs.py` (pure: club tags, summaries, ranked tiers, request budget), `bot/brawltools.py` (API client), `bot/cogs/club_overview.py` (`/club` group, 30 min loop, views). Built with Components V2 (`LayoutView`), so discord.py >= 2.6. Limits: 40 components and 4000 characters per message, both covered by a worst-case test. An 8th club still fits, a 9th does not.
- Tables: `club_snapshots` (raw API payload per club), `player_ranked`. Message location is in `kv` under `club_overview`.
- Quota: 500 requests/day per IP without a key. 7 clubs x 48 = 336, the rest goes to ranked lookups (one request per player) through `ranked_budget`. Any new feature that calls the API has to fit in this, or needs the free key (3,000/day).
- Icons are application emojis, uploaded once from `bot/data/assets/emojis` on startup.

### Club logs (2026-12-09)

- Every check of a club is diffed against the last snapshot (`diff_club` in `bot/clubs.py`), so logs cost no extra API requests. `link_moves` marks moves between TPCD clubs (same check, or a leave within 7 days) and rejoins, and works out how long a leaver stayed from our own join records.
- Events go into the `club_events` table, then `club_overview` dispatches `club_changes` after the ranked refresh (so new members already have a rank). `bot/cogs/club_logs.py` only renders and posts: one message per club per check, split if it gets long. Setup lives in `kv` under `club_logs`: `{"guild_id", "channels": {club tag: channel id}}`. A deleted channel is dropped on the next post.
- The check interval is 10 minutes with `BRAWLTOOLS_API_KEY` set (about 1,000 of the 3,000 daily requests), 30 without. A gap of over 3 intervals (bot or API down) adds a "Sometime in the last ..." line.
- History import: on the first check after deploy, BrawlTools' `/clubs/{tag}/log?limit=250` (needs the key; 250 is the max and there is no paging) is copied into `club_events` with `"source": "brawltools"`, once per club (`kv` key `club_history_imported`). That covers 9 to 22 months per club, so "time in the club" and rejoins work for older members. Anything within 3 hours of an event the bot saw itself is skipped as a duplicate.

- Player links go through `player_link` in `club_overview.py`. In normal bot messages Discord shows a masked link as raw text if its label has an emoji or `:shortcode:` (command replies are exempt), and it doesn't process backslash escapes in the label. So only the letters are linked, emoji sit next to the link, and a name with no letters gets its tag as the link. Read from Discord's web client on 2026-12-29.

### Trophy progression (2026-12-10)

- Days run midnight to midnight in `TIMEZONE` (`REPORT_HOUR` in `bot/clubs.py`; BrawlTools used 4 AM, the owner picked Monday 12 AM). The first check of each day saves every member's trophies into `member_trophies` (kept 70 days), then `club_new_day` is dispatched. On Mondays `club_logs` posts last week's progression for each club that has a log channel.
- Progress = current trophies minus the player's first saved row in the period. Players whose first row is later or in another club get 🆕. If most members went down, a note says a trophy reset probably happened.
- `/club progress` (staff, ephemeral) shows today, this week or this month on demand. The first week and month after deploy are partial and say so.

### Levels (2026-12-10, replaces AmariBot)

- Matches Amari exactly so imported XP keeps everyone's level: total XP for level L is `20*(L-1)^2 + 35` (from Amari's own XP calculator at amaribot.com/xp-info), 1 XP per message, 8 s cooldown per user (Amari's defaults, TPCD never changed them as far as we know). Pure logic in `bot/levels.py`, card in `bot/rank_card.py`, cog in `bot/cogs/levels.py`, table `levels(user_id, xp, weekly_xp, name, updated_at)`.
- Level roles stack (checked on the server: members hold every role up to their level). The bot adds missing ones only on a level-up, never strips any.
- `/xp import` reads Amari's public leaderboard (`amaribot.com/api/leaderboard?guildId=&page=`, header `x-user-agent: Amari-bot-v1`, 50 a page; page 2 repeats the last row of page 1). If ranks shift mid-import and someone goes missing it reads again. Overwrites XP (and weekly XP until our first weekly reset) for everyone on Amari's board, keeps the rest. 477 members at the time of writing, every Amari level matched the formula.
- Level-up messages are off by default (`/xp levelups`) so they don't double up while Amari is still in the server. Reward levels use TPCD's texts from Amari's `announce level` (reworded a bit, no em dashes); other levels use Amari's default "Congrats, you have now reached Level N" plus the next reward. Only the member is pinged, never the role.
- Weeks run Monday 12 AM to Monday 12 AM (`TIMEZONE`). A one minute loop and every counted message call `roll_week`, so the cutoff is exact and a restart or outage over midnight is caught up. `close_week` copies weekly XP into `weekly_results` and sets it to 0. The top 5 (ties share a place; only 8 to 15 members earn XP in a normal week, so not a top 10) are posted in #levels and pinged, with a podium image from `bot/winners_card.py`. If drawing fails it posts text only, and if Discord is down it retries for a day. `/xp winners` previews it. State is in `kv` under `weekly_xp`. The first count carries over from Amari (last reset by hand 2026-12-06), so the first post says it covers more than a week.
- XP only counts in channels @everyone can see (`earns_xp`). Until 2026-12-30 our bot also counted staff channels and tickets, which Amari can't see, so it ran 139 XP ahead in total. `/xp import` lines them up again. It stops touching weekly XP after our first weekly reset, because Amari's weekly count isn't the same week.
- Not copied from Amari: voice XP, per-channel multipliers, no-XP channels (the API doesn't expose TPCD's settings).
- Switching over: run `/xp import` right before kicking Amari, then `/xp levelups` to turn on our messages.

### Verification (2026-12-28, replaces BrawlTools' verification)

- `bot/accounts.py` (pure: role ids, which roles and nickname a set of accounts should give, the BrawlTools log parser, proof icons), `bot/cogs/verification.py`, table `bs_accounts` (one row per tag, a member can have up to 3). Settings in `kv` under `verification`: `{"sync", "proof"}`. Sync is off until staff turn it on.
- The rules were checked against BrawlTools' last sync: trophy role = current trophies, ranked role = `highestRanked` (44 of 45 sampled members; the current `ranked` matched 1), position role = in-game role, one trophy and one ranked role at a time. On a dry run at least 122 of 149 imported members already had exactly the roles and nickname the bot would give.
- `club_overview` dispatches `clubs_refreshed` after every check. Club, position and trophies come from the club snapshots and ranked from the profiles the ranked refresh reads anyway (`ClubOverview.profiles`), so only linked members outside our clubs cost requests: one profile each per 20 hours, at most 5 per check.
- When someone disappears from a club's member list, their own profile has to agree before the club role goes, so a bad API response can't strip people. @Club Member follows through `club_sync`.
- `nick_name` on an account is the in-game name the nickname was made from. That's how a rename in the game is told apart from a nickname the member chose.
- Proof: switch to a random icon from `PROOF_ICONS` (early trophy road icons, so every established account owns them; from the game's `player_thumbnails.csv`). Images are at `cdn.brawltools.net/player-icons/{id}.png`. A proven claim moves the account from whoever had it. Unfinished checks are kept in `kv` under `verification_checks` (one per member, 1 hour, same icon on every retry) because phones drop ephemeral messages when Discord goes to the background; Verify on the panel or `/verify` resumes one, and the Check button is a persistent `PanelButton`.
- `/verification import` reads #verify-log, where BrawlTools logged every link, and trusts only messages by BrawlTools itself. "Verification completed." is in the embed's title and the link in its description, so both have to be read. It covers about 150 of the 175 verified members; the rest have to verify again (`/verification status` lists them). Members whose main account was missing but whose alt was in the log got only the alt linked, so the first sync took their club role; staff link the main with `/verification link`.

### BrawlTools replacement roadmap

The BrawlTools Discord bot shut down in December 2026. Their API stays up. The bot was closed source, but its command docs are archived: `web.archive.org/web/2026/https://docs.brawltools.net/books/commands`.

1. [x] Club overview
2. [x] Club logs
3. [x] Verification
4. [x] Blacklist (`/blacklist`), alerts need a channel first
5. [x] Player stats (`/me`, `/stats`), the most used BrawlTools command in TPCD by far
6. [x] Best build, events, leaderboards, team search

How often TPCD used each BrawlTools command (slash commands, September 2025 to December 2026): me 293 (59 people), leaderboard 63, best build 53, club 42, everything else under 10.

### The feature batch (2027-01-02)

- **Builds, events, what to play:** `bot/meta.py` (pure), `bot/cogs/meta.py`. `/events` is cached 5 minutes, a build picture 12 hours (it's a heavy request, 200/day). The pictures credit uWarriors, so leave them as they are. Win rates come as two lists of 10 per map, high and low trophies; `/play` looks a brawler up in the list that fits its trophies (1,000+ is high) and then in the other.
- **Compare:** `bot/compare_card.py`. `/compare` and `/play` load players with `Profile.quick`, which needs no heavy requests. Use that for anything that doesn't show battles or seasons.
- **Team finder:** `bot/cogs/teams.py`, posts in #bs-chat and pings LFTeammates (members can't mention that role themselves). Open posts are in `kv` under `teams`, last pings under `team_pings`. AutoMod doesn't check what a bot posts, which is why notes refuse links. Leaving and joining again pings nobody.
- **Highlights:** `bot/cogs/highlights.py`, both posts off until staff pick a channel (`kv` `highlights`). `milestones_reached` keeps everyone's best, so nothing is posted twice. Nobody is congratulated before their profile was read once, because only the profile knows their old records. The Monday post uses `member_trophies` from Monday to Monday, same as the club logs, and the podium from `winners_card.py`.
- **Blacklist:** table `blacklist`, `bot/cogs/blacklist.py`. Listens to `club_changes` and to `account_linked`, which the verification cog dispatches for every new link (not for `/verification import`).
- **Club tools:** `/club inactive`, `unlinked` and `history` in `bot/cogs/club_tools.py`, from stored data only. The commands sit in the club overview cog because it owns `/club`. Inactive means the trophies didn't change between the midnight records; someone who only plays ranked looks inactive too.

### Brawl Stars leaderboards (2027-01-02)

- `bot/boards.py` (pure), `bot/cogs/boards.py` (view, paging, menu). The commands are in the levels cog because it owns the `/leaderboard` group, and only call `Boards.show`.
- No API requests: trophies come from the club snapshots, pushes from `member_trophies` (same start as `/club progress`), ranks from `player_ranked`. That table now has an `elo` column, filled by the same ranked refresh; ranks saved without it are read again in the first refresh after the update.
- Only members of the seven clubs are ranked, linked or not. Names link to BrawlTools; the viewer's own linked accounts are marked "(you)".

### Player stats (2027-01-02)

- `bot/profile.py` (pure: reads the API's player, battle log and season data), `bot/profile_card.py` (Pillow: the card and the season chart), `bot/cogs/profile.py`. Nothing is stored; a loaded profile is reused for 90 s, finished seasons for 3 h, pictures until restart.
- Requests per new profile: player + battle log (normal allowance), seasons (heavy, 200/day, one a second) and `/push` (heavy) only when we have no midnight record of our own, so mostly for people outside our clubs. `BrawlToolsClient` keeps the last 5 heavy ones unused and retries once on a 429. Each member can load 12 new profiles per 10 minutes.
- This season = trophies now minus `trophyEnd` of the last finished season, which is what the BrawlTools bot showed. A brawler gains a prestige level every 1,000 trophies (checked against the game's own totals).
- Left out on purpose: BrawlTools' "cost to max" (theirs showed -9,000 coins) and `seasonHighestTrophies`, which is far below the current trophies and doesn't seem to be updated.
- Menus are `DynamicItem` selects (`tpcd:me:<owner>:<tag>`, `tpcd:meacc:<owner>:<page>`), so they keep working after a restart.

### Club Member sync (2026-07-19)

- `bot/cogs/club_sync.py`: keeps @Club Member (1372179943538299021) equal to "has any TPCD¹..⁷ club role" (7 ids hardcoded in CLUB_ROLE_IDS). Live via on_member_update (only fires when club/member roles changed), plus `tasks.loop(hours=6)` reconcile that also runs at startup. `/clubsync` (staff) forces it and reports counts. Members intent is now enabled unconditionally in `__main__.py` (welcome/goodbye, club sync, and giveaway re-validation all rely on it). Bot's Manage Roles + position verified: TPCD Bot role at 123, Club Member at 87.

### Giveaways (2026-07-08, replaces Giveaway Boat)

- `bot/giveaway.py` (pure): `parse_duration` ("1d6h" style, 10s..60d, rejects stray text) and `draw_winners` (weighted unique draw with exclusion; statistically verified). `bot/cogs/giveaways.py`: `/giveaway` group (create/end/reroll/cancel/list/entries), persistent `GiveawayView` (Enter toggles entry, Participants shows counts) resolved by message id.
- Tables: `giveaways` (prize, host_id, winners_count, required_roles json + role_logic all/any, bonus_role_id + bonus_entries, image_name, ends_at, ended/cancelled, winners_json), `giveaway_entries` (UNIQUE giveaway/user, entries = weight).
- Eligibility checked at click time (clear missing-roles message) AND re-validated at draw (`_valid_weights`: member still present, still qualifies, bonus recomputed). Reroll excludes all previously stored winners and appends new ones.
- Ending: APScheduler DateTrigger per giveaway + startup sweep (same pattern as poll finalize; sweep wrapped in try/except so it can't die silently). Embed count edits throttled to one per 3s per giveaway (`refresh_message`).
- Images: attachment re-uploaded onto the giveaway message, referenced via `attachment://` (slash-command attachment URLs expire, so storing the URL would break on long giveaways). Embed edits preserve attachments.
- Uses `asyncio.create_task` (not bot.loop) in cog_load so the cog loads in offline tests.

### /tournament schedule (2026-07-06)

- Creates a native Discord Scheduled Event (`guild.create_scheduled_event`, entity_type external, guild_only, end_time = start + duration). Params: date (YYYY-MM-DD), time (HH:MM), title (defaults to active tournament name), duration_hours (clamped 1-24), location (defaults to `#channel`), description, timezone (IANA, default config.timezone), ping_participants. Sets the event cover to EVENT_BANNER (the welcome banner) when present. Posts the event link with `<t:unix:F>`/`<t:unix:R>` timestamps so it renders in each viewer's local time + countdown. **Needs Manage Events perm** (checked up front). Parsing/timezone logic offline-tested.

### Scramble / random teams (2026-07-06)

- New `mode='scramble'`: players sign up solo (SoloRegView, `registers_individually(t)` covers solo+scramble), then `/tournament start` calls `_form_scramble_teams`: shuffles participants, groups into `len//team_size` teams (leftovers spread as +1 subs, so every team >= team_size), creates team rows, `assign_participant_team` on each, then `set_tournament_mode(tid, 'team')` — so all post-start logic is plain team mode. Needs >= 2*team_size players. `_teams_drawn_text` posts the reveal with pings. `team_size_of` and `registers_individually` treat scramble correctly.
- create size choices encode scramble as "s2"/"s3" (parsed in create). Offline-tested: everyone placed, teams >= size, flips to team, runs a bracket.

### Duo + round robin + announce (2026-07-06)

- **Sizes:** solo/duo/trio. `mode` stays 'solo'/'team'; `team_size` (1/2/3) is the source of truth. `team_size_of(t)`, `vs_label(t)` derive labels. Team registration flow (modal → UserSelect picker) is sized by `team_size` — the picker's min/max are set in `TeammatePickView.__init__`. `/tournament register` makes player3 optional.
- **Round robin:** `tournaments.format` ('single_elim'/'round_robin'). Pure `build_round_robin` (circle method) + `round_robin_standings` (wins → game diff from scores → head-to-head) in `bot/tournament.py`. RR matches reuse the matches table with next pointers NULL and all status 'ready'; no advancement. Champion = top of final standings once every match is done. `render_standings` in bracket_render.py draws the table image. Cog dispatches on format: `display_message`, `_finish_report_rr` vs `_finish_report_elim`.
- **/tournament announce:** promo card + `ParticipantButton` (DynamicItem, role id + player goal in custom_id, toggles PARTICIPANT_ROLE_ID = 1380414459050332160, live count via `role.members`, edits the "Signed up" field). Params: title, host, schedule, size, best_of, sponsor, min_players, coordinate_in, notes, ping_everyone. Needs Manage Roles + bot role above the participant role (same as self-roles).
- Offline-tested: RR schedule (2-12 entrants, complete + no dupes), standings ranking, renders visually verified. Not yet live-tested against real Discord.

### UI layer (upgraded 2026-07-05)

- **`bot/bracket_render.py`**: pure Pillow renderers. `render_bracket(...)` draws the full bracket as a Discord-dark PNG (round columns with QUARTERFINALS/SEMIFINALS/GRAND FINAL labels, seed numbers, gold winner rows, scores, elbow connectors, BYE/TBD states, CHAMPION strip); `render_champion(...)` draws a gold banner with team name + roster. Fonts: DejaVu (Ubuntu, `fonts-dejavu-core` installed on the server), Segoe/Arial on Windows, Pillow bundled fallback. Brackets over `MAX_BRACKET_SIZE` (32) fall back to the text embed, as does any render exception (try/except in `bracket_message`).
- **Registration views**: `SoloRegView` (Join/Leave buttons) and `TeamRegView` (Register team/Withdraw team). Both persistent with static custom_ids, re-registered in cog_load. Team flow: button → `TeamNameModal` (text input) → ephemeral `TeammatePickView` (a `discord.ui.UserSelect`, min/max 2, + Confirm/Cancel) → `register_team()` shared helper (also used by the slash command).
- **Report flow posts, in order**: result card (round label, optional score, random flavor line from WIN_LINES/LOSE_LINES, full-roster pings) → champion banner if final → updated bracket image → "Up next" card pinging the match that just became ready.
- **`/tournament start`** posts the bracket image + a "First matchups" message pinging all round-1 pairings.
- `matches.score` column added via MIGRATIONS; `resolve_match(..., score=None)`.

## Key decisions (owner-made, don't relitigate)

| Decision | Choice |
|---|---|
| Post time | 9:00 AM IST daily |
| If a member already posted a poll that day | **Bot posts anyway** (no skip logic; owner explicitly chose this over rule-strict skipping) |
| Scope | "Go full on": SQLite + analytics + full command set, not a minimal JSON-file service |
| Storage | SQLite over JSON state files |
| Hosting | Oracle Always Free (owner had the instance for NITC bot); didn't wait for GitHub Education |
| BrawlTools | Reversed 2026-12-08: the BrawlTools bot shut down, so TPCD Bot now replaces its useful features (see roadmap above). Other niches: manager application pipeline, inter-club tournaments, transfer tracking |

## Question bank design

200 questions in 7 categories, weighted toward what the channel's history proved engages: debate bait and rivalry binaries. gaming_general 42, brawl_stars 35, hot_takes 34, this_or_that 34, hypotheticals 20, sports_pop_culture 20, food 15. (Clash Royale was retired 2026-07-07 — CR no longer relevant to TPCD. The bank carries `retired_categories`, and `db.seed` deletes unused questions in those categories on startup so a removed category actually leaves the live pool; already-posted questions are kept for history.)

Channel rule 7 is NO repeat questions ever. The 13 polls posted manually before the bot existed are in `pre_used` in the JSON and seeded with `used_at` set, so they're unpickable. Avoid adding questions on already-used topics: favorite legendary brawler, house pets, song genres, boost perks, event choice, overrated foods, superpowers, space settlement, FIFA 26 teams, dogs vs cats.

Discord limits enforced by seed_check: question ≤300 chars, options 2-10, each ≤55 chars. Run `python -m bot.seed_check` after editing the JSON. New JSON questions are picked up on restart (INSERT OR IGNORE by id); `/poll add` works live.

## Production deployment

- Instance: Ubuntu 24.04, VM.Standard.E2.1.Micro (1 GB RAM). Concrete IP, instance name, and SSH key location live in the **untracked `OPS.md`** in the project root on the dev machine
- Bot at `/opt/tpcd-bot`, own venv, runs as no-login system user `tpcdbot`, `.env` chmod 600
- systemd: `tpcd-bot.service`, enabled on boot, Restart=on-failure
- 2G swapfile present; NITC bot shares the box (service `nitc-bot` planned/deployed separately)
- Ops one-liners are in HOSTING.md (logs, restart, DB backup, redeploy procedure)

## Gotchas (learned the hard way)

1. **Token mixups are destructive.** On launch day the owner pasted the NITC bot's token into TPCD's .env; the startup `tree.sync()` wiped NITC Bot's global slash commands (restored when NITC bot next syncs). Always check the "Logged in as ..." log line matches the intended bot before calling a deploy done.
2. **Never run the bot locally now.** The server DB is authoritative. A local copy = duplicate command replies + duplicate 9 AM polls (separate DBs mean the dedupe guard can't see each other).
3. `.env.example` had a real token pasted into it at one point and it is NOT gitignored. Before ever running `git init`/pushing, confirm it holds placeholders only. The exposed NITC token ideally should be reset in the dev portal.
4. `POLL_CHANNEL_ID` must be the bare snowflake, not a channel URL (owner pasted a URL once; config has no URL parsing).
5. `ADMIN_ROLE_IDS` in the server's `.env` is still empty (owner had put a user id there, which does nothing). Owner override covers him meanwhile. Fill with Captain / 1st Commander / Manager role ids, then `systemctl restart tpcd-bot`.
6. Slash commands are global-synced; new-app propagation plus Discord client caching can hide them. Ctrl+R the client first; if truly absent, re-authorize with `scope=bot+applications.commands`.
7. Oracle Always Free may reclaim instances idling under ~20% CPU for a week. If the instance stops, just start it again; services are enabled and come back on boot.
8. discord.py warns about missing message content intent at startup; harmless (prefix commands unused).

## Pending / backlog

- [ ] Fill `ADMIN_ROLE_IDS` on the server and restart (gotcha 5)
- [x] ~~Clean the real token out of .env.example~~ (done 2026-07-05, placeholders restored) — still worth resetting the NITC token that sat in it
- [x] ~~git init + private GitHub repo~~ (done 2026-07-05: ryuoraiden/tpcd-bot, private. Commit per change from now on so upgrades have history)
- [x] ~~Verify the first scheduled 9 AM IST poll fires~~ (confirmed 2026-07-05: fired on schedule, finalize job queued)
- [ ] Verify NITC Bot's slash commands recovered after its next start (gotcha 1)
- [ ] Occasional `scp` backup of `/opt/tpcd-bot/data/tpcd.db`
- [ ] Bank runs dry around year-end at 1/day (200 questions, ~187 days from launch); low-pool DM gives warning at 14 left
- [x] ~~Live-test tournaments~~ (done 2026-07-05: real 3v3 ran end to end, bracket/byes/champion all correct. Surfaced two render bugs, both fixed: CJK glyphs drew as boxes -> names now sanitized; long team names truncated -> wider boxes)
- **Copy rule for all bot output:** owner rejects "AI-sounding" text. No theatrical flavor lines, no em dashes, sparse emoji, consolidated pings, blank lines between message sections. Write what a human organizer would type.
- [ ] Tournament niceties not yet built: per-match score/best-of, letting participants self-report (currently staff-only), image bracket rendering (text embeds only), round-robin format (only single-elim), variable team size (hardcoded 3v3 via TEAM_SIZE in tournaments.py)
- [ ] Future features (owner's doc, backburner): manager application pipeline with Commander voting, cross-club transfer tracking. Inter-club tournament automation is now DONE (single-elim). Add new features as cogs in the `COGS` list in `__main__.py`

## Owner preferences (apply to all interactions)

Casual, direct tone. **No em dashes.** Structured outputs: tables, ready-to-copy templates. Automation over anything needing daily manual input. Honest reframes over cheerleading. He works in mission-mode bursts.
