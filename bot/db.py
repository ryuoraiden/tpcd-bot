"""aiosqlite storage: question bank, posted polls, key-value state."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id           TEXT PRIMARY KEY,
    category     TEXT NOT NULL,
    question     TEXT NOT NULL,
    options_json TEXT NOT NULL,
    style        TEXT NOT NULL DEFAULT 'preference',
    source       TEXT NOT NULL DEFAULT 'bank',
    added_by     INTEGER,
    used_at      TEXT,
    skipped      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS polls (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id   TEXT NOT NULL REFERENCES questions(id),
    message_id    INTEGER,
    channel_id    INTEGER,
    posted_at     TEXT NOT NULL,
    closes_at     TEXT NOT NULL,
    total_votes   INTEGER,
    winner_option TEXT,
    results_json  TEXT,
    finalized     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS tournaments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    game           TEXT NOT NULL,
    format         TEXT NOT NULL DEFAULT 'single_elim',
    status         TEXT NOT NULL DEFAULT 'open',
    guild_id       INTEGER,
    channel_id     INTEGER,
    message_id     INTEGER,
    created_by     INTEGER,
    created_at     TEXT NOT NULL,
    bracket_size   INTEGER,
    rounds         INTEGER,
    winner_user_id INTEGER
);
CREATE TABLE IF NOT EXISTS participants (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id),
    user_id       INTEGER NOT NULL,
    display_name  TEXT NOT NULL,
    seed          INTEGER,
    UNIQUE(tournament_id, user_id)
);
CREATE TABLE IF NOT EXISTS matches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id  INTEGER NOT NULL REFERENCES tournaments(id),
    match_no       INTEGER NOT NULL,
    round          INTEGER NOT NULL,
    pos            INTEGER NOT NULL,
    p1_user_id     INTEGER,
    p2_user_id     INTEGER,
    winner_user_id INTEGER,
    status         TEXT NOT NULL DEFAULT 'pending',
    next_match_no  INTEGER,
    next_slot      INTEGER,
    UNIQUE(tournament_id, match_no)
);
CREATE TABLE IF NOT EXISTS teams (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id   INTEGER NOT NULL REFERENCES tournaments(id),
    name            TEXT NOT NULL,
    captain_user_id INTEGER NOT NULL,
    seed            INTEGER
);
CREATE TABLE IF NOT EXISTS giveaways (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    prize          TEXT NOT NULL,
    description    TEXT,
    host_id        INTEGER,
    guild_id       INTEGER,
    channel_id     INTEGER,
    message_id     INTEGER,
    winners_count  INTEGER NOT NULL DEFAULT 1,
    required_roles TEXT,
    role_logic     TEXT NOT NULL DEFAULT 'all',
    bonus_role_id  INTEGER,
    bonus_entries  INTEGER NOT NULL DEFAULT 0,
    image_name     TEXT,
    created_by     INTEGER,
    created_at     TEXT NOT NULL,
    ends_at        TEXT NOT NULL,
    ended          INTEGER NOT NULL DEFAULT 0,
    cancelled      INTEGER NOT NULL DEFAULT 0,
    winners_json   TEXT
);
CREATE TABLE IF NOT EXISTS giveaway_entries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    giveaway_id INTEGER NOT NULL REFERENCES giveaways(id),
    user_id     INTEGER NOT NULL,
    entries     INTEGER NOT NULL DEFAULT 1,
    joined_at   TEXT NOT NULL,
    UNIQUE(giveaway_id, user_id)
);
CREATE TABLE IF NOT EXISTS sticky_messages (
    channel_id       INTEGER PRIMARY KEY,
    guild_id         INTEGER NOT NULL,
    content          TEXT NOT NULL,
    style            TEXT NOT NULL DEFAULT 'plain',
    image_url        TEXT,
    image_file       TEXT,
    active           INTEGER NOT NULL DEFAULT 1,
    every_messages   INTEGER NOT NULL DEFAULT 5,
    after_seconds    INTEGER NOT NULL DEFAULT 15,
    message_count    INTEGER NOT NULL DEFAULT 0,
    last_message_id  INTEGER,
    last_posted_at   REAL NOT NULL,
    created_by       INTEGER NOT NULL,
    updated_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_sticky_messages_guild
    ON sticky_messages(guild_id, active);
CREATE TABLE IF NOT EXISTS club_snapshots (
    tag        TEXT PRIMARY KEY,
    data_json  TEXT NOT NULL,
    fetched_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS player_ranked (
    tag        TEXT PRIMARY KEY,
    ranked     INTEGER,
    fetched_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS club_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    club_tag    TEXT NOT NULL,
    kind        TEXT NOT NULL,
    player_tag  TEXT NOT NULL DEFAULT '',
    data_json   TEXT NOT NULL,
    at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_club_events_player
    ON club_events(player_tag, kind, at);
CREATE TABLE IF NOT EXISTS bs_accounts (
    tag        TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    name       TEXT NOT NULL DEFAULT '',
    nick_name  TEXT NOT NULL DEFAULT '',
    trophies   INTEGER NOT NULL DEFAULT 0,
    ranked     INTEGER,
    club       TEXT NOT NULL DEFAULT '',
    position   TEXT NOT NULL DEFAULT '',
    source     TEXT NOT NULL DEFAULT 'verify',
    linked_at  REAL NOT NULL DEFAULT 0,
    checked_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bs_accounts_user ON bs_accounts (user_id);
CREATE TABLE IF NOT EXISTS levels (
    user_id     INTEGER PRIMARY KEY,
    xp          INTEGER NOT NULL DEFAULT 0,
    weekly_xp   INTEGER NOT NULL DEFAULT 0,
    name        TEXT NOT NULL DEFAULT '',
    updated_at  REAL
);
-- Everyone's XP in each finished week; `week` is the Monday it started.
CREATE TABLE IF NOT EXISTS weekly_results (
    week        TEXT NOT NULL,
    user_id     INTEGER NOT NULL,
    xp          INTEGER NOT NULL,
    PRIMARY KEY (week, user_id)
);
-- Each member's trophies at the first check of every day (days start at midnight).
CREATE TABLE IF NOT EXISTS member_trophies (
    day         TEXT NOT NULL,
    player_tag  TEXT NOT NULL,
    club_tag    TEXT NOT NULL,
    trophies    INTEGER NOT NULL,
    PRIMARY KEY (day, player_tag)
);
-- Players staff don't want in the clubs.
CREATE TABLE IF NOT EXISTS blacklist (
    tag         TEXT PRIMARY KEY,
    name        TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL,
    added_by    INTEGER NOT NULL,
    added_at    REAL NOT NULL
);
"""

# Applied on connect for tables that predate a column. Each is tried once;
# "duplicate column name" means it already ran, which is fine.
MIGRATIONS = [
    "ALTER TABLE tournaments ADD COLUMN mode TEXT NOT NULL DEFAULT 'solo'",
    "ALTER TABLE tournaments ADD COLUMN team_size INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE participants ADD COLUMN team_id INTEGER",
    "ALTER TABLE participants ADD COLUMN is_captain INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE matches ADD COLUMN score TEXT",
    "ALTER TABLE sticky_messages ADD COLUMN image_file TEXT",
    "ALTER TABLE player_ranked ADD COLUMN elo INTEGER",
]

# matches.p1_user_id / p2_user_id / winner_user_id hold an "entrant" id:
# a user id in solo tournaments, a team id in team (3v3) tournaments.


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "Database not connected"
        return self._conn

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA)
        for statement in MIGRATIONS:
            try:
                await self._conn.execute(statement)
            except aiosqlite.OperationalError as e:
                if "duplicate column name" not in str(e):
                    raise
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    # -- kv ------------------------------------------------------------

    async def kv_get(self, key: str) -> str | None:
        async with self.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
        return row["value"] if row else None

    async def kv_set(self, key: str, value: str | None) -> None:
        if value is None:
            await self.conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        else:
            await self.conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
        await self.conn.commit()

    # -- clubs ------------------------------------------------------------

    async def save_club_snapshot(self, tag: str, data: dict[str, Any], fetched_at: float) -> None:
        await self.conn.execute(
            "INSERT INTO club_snapshots (tag, data_json, fetched_at) VALUES (?, ?, ?) "
            "ON CONFLICT(tag) DO UPDATE SET data_json = excluded.data_json, "
            "fetched_at = excluded.fetched_at",
            (tag, json.dumps(data, ensure_ascii=False), fetched_at),
        )
        await self.conn.commit()

    async def club_snapshots(self) -> dict[str, tuple[dict[str, Any], float]]:
        async with self.conn.execute("SELECT * FROM club_snapshots") as cur:
            return {
                row["tag"]: (json.loads(row["data_json"]), row["fetched_at"])
                for row in await cur.fetchall()
            }

    async def save_player_ranked(self, tag: str, ranked: int | None, fetched_at: float,
                                 elo: int | None = None) -> None:
        await self.conn.execute(
            "INSERT INTO player_ranked (tag, ranked, fetched_at, elo) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tag) DO UPDATE SET ranked = excluded.ranked, "
            "fetched_at = excluded.fetched_at, elo = excluded.elo",
            (tag, ranked, fetched_at, elo),
        )
        await self.conn.commit()

    async def player_ranked(self) -> dict[str, tuple[int | None, float]]:
        async with self.conn.execute("SELECT * FROM player_ranked") as cur:
            return {row["tag"]: (row["ranked"], row["fetched_at"]) for row in await cur.fetchall()}

    async def player_elo(self) -> dict[str, int]:
        """Ranked points, for everyone whose points were saved (older rows have none)."""
        async with self.conn.execute("SELECT tag, elo FROM player_ranked WHERE elo IS NOT NULL") as cur:
            return {row["tag"]: row["elo"] for row in await cur.fetchall()}

    async def add_club_events(self, events: list[tuple[dict[str, Any], float]]) -> None:
        """(event, time) pairs; each event is a dict with at least club, kind and player."""
        await self.conn.executemany(
            "INSERT INTO club_events (club_tag, kind, player_tag, data_json, at) VALUES (?, ?, ?, ?, ?)",
            [(e["club"], e["kind"], e["player"], json.dumps(e, ensure_ascii=False), at) for e, at in events],
        )
        await self.conn.commit()

    async def club_event_times(self) -> dict[tuple[str, str, str], list[float]]:
        """{(club, kind, player): [times]} for every stored event."""
        out: dict[tuple[str, str, str], list[float]] = {}
        async with self.conn.execute("SELECT club_tag, kind, player_tag, at FROM club_events") as cur:
            for row in await cur.fetchall():
                out.setdefault((row["club_tag"], row["kind"], row["player_tag"]), []).append(row["at"])
        return out

    async def save_member_trophies(self, day: str, rows: list[tuple[str, str, int]]) -> None:
        """(player, club, trophies) rows; the first save of a day is kept."""
        await self.conn.executemany(
            "INSERT OR IGNORE INTO member_trophies (day, player_tag, club_tag, trophies) VALUES (?, ?, ?, ?)",
            [(day, *row) for row in rows],
        )
        await self.conn.commit()

    async def first_member_trophies(self, since: str, players: list[str]) -> dict[str, tuple[str, str, int]]:
        """{player: (day, club, trophies)} from each player's first record on or after `since`."""
        if not players:
            return {}
        marks = ",".join("?" * len(players))
        # SQLite fills the bare columns from the row that has the MIN(day).
        async with self.conn.execute(
            f"SELECT player_tag, club_tag, trophies, MIN(day) AS day FROM member_trophies "
            f"WHERE day >= ? AND player_tag IN ({marks}) GROUP BY player_tag",
            (since, *players),
        ) as cur:
            return {
                row["player_tag"]: (row["day"], row["club_tag"], row["trophies"])
                for row in await cur.fetchall()
            }

    async def trophy_history(self, players: list[str]) -> dict[str, list[tuple[str, int]]]:
        """{player: [(day, trophies), ...]}, oldest first."""
        if not players:
            return {}
        marks, found = ",".join("?" * len(players)), {}
        async with self.conn.execute(
            f"SELECT player_tag, day, trophies FROM member_trophies WHERE player_tag IN ({marks}) ORDER BY day", players
        ) as cur:
            for row in await cur.fetchall():
                found.setdefault(row["player_tag"], []).append((row["day"], row["trophies"]))
        return found

    async def player_events(self, tag: str) -> list[tuple[dict[str, Any], float]]:
        """Everything a player did in our clubs, newest first."""
        async with self.conn.execute(
            "SELECT data_json, at FROM club_events WHERE player_tag = ? ORDER BY at DESC", (tag,)
        ) as cur:
            return [(json.loads(row["data_json"]), row["at"]) for row in await cur.fetchall()]

    # -- blacklist ----------------------------------------------------------

    async def blacklist(self) -> dict[str, dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM blacklist") as cur:
            return {row["tag"]: dict(row) for row in await cur.fetchall()}

    async def blacklist_add(self, tag: str, name: str, reason: str, by: int, at: float) -> None:
        await self.conn.execute(
            "INSERT OR REPLACE INTO blacklist (tag, name, reason, added_by, added_at) VALUES (?, ?, ?, ?, ?)",
            (tag, name, reason, by, at))
        await self.conn.commit()

    async def blacklist_remove(self, tag: str) -> bool:
        cur = await self.conn.execute("DELETE FROM blacklist WHERE tag = ?", (tag,))
        await self.conn.commit()
        return cur.rowcount > 0

    async def first_trophy_day(self) -> str | None:
        async with self.conn.execute("SELECT MIN(day) FROM member_trophies") as cur:
            return (await cur.fetchone())[0]

    async def prune_member_trophies(self, before: str) -> None:
        await self.conn.execute("DELETE FROM member_trophies WHERE day < ?", (before,))
        await self.conn.commit()

    # -- linked Brawl Stars accounts ----------------------------------------

    async def save_accounts(self, rows: list[dict[str, Any]]) -> None:
        """Insert or replace linked accounts; a tag belongs to one member."""
        await self.conn.executemany(
            "INSERT OR REPLACE INTO bs_accounts (tag, user_id, name, nick_name, trophies, ranked, club, "
            "position, source, linked_at, checked_at) VALUES (:tag, :user_id, :name, :nick_name, :trophies, :ranked, :club, "
            ":position, :source, :linked_at, :checked_at)",
            rows,
        )
        await self.conn.commit()

    async def accounts(self) -> list[dict[str, Any]]:
        async with self.conn.execute("SELECT * FROM bs_accounts ORDER BY linked_at, tag") as cur:
            return [dict(row) for row in await cur.fetchall()]

    async def delete_account(self, tag: str) -> None:
        await self.conn.execute("DELETE FROM bs_accounts WHERE tag = ?", (tag,))
        await self.conn.commit()

    # -- levels -----------------------------------------------------------

    async def add_xp(self, user_id: int, amount: int, name: str, at: float) -> int:
        """Add XP (and weekly XP); returns the new total."""
        async with self.conn.execute(
            "INSERT INTO levels (user_id, xp, weekly_xp, name, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET xp = xp + excluded.xp, "
            "weekly_xp = weekly_xp + excluded.weekly_xp, name = excluded.name, "
            "updated_at = excluded.updated_at RETURNING xp",
            (user_id, amount, amount, name, at),
        ) as cur:
            total = (await cur.fetchone())[0]
        await self.conn.commit()
        return total

    async def get_xp(self, user_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute("SELECT * FROM levels WHERE user_id = ?", (user_id,)) as cur:
            return await cur.fetchone()

    async def all_xp(self) -> list[aiosqlite.Row]:
        async with self.conn.execute("SELECT * FROM levels") as cur:
            return list(await cur.fetchall())

    async def xp_count(self) -> int:
        async with self.conn.execute("SELECT COUNT(*) FROM levels") as cur:
            return (await cur.fetchone())[0]

    async def import_xp(self, rows: list[tuple[int, int, int, str]], at: float, *, weekly: bool = True) -> None:
        """(user id, xp, weekly xp, name) rows replace whatever is stored for those users.
        With `weekly` off, their weekly XP stays as it is."""
        await self.conn.executemany(
            "INSERT INTO levels (user_id, xp, weekly_xp, name, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET xp = excluded.xp, "
            + ("weekly_xp = excluded.weekly_xp, " if weekly else "")
            + "name = excluded.name, updated_at = excluded.updated_at",
            [(uid, xp, week if weekly else 0, name, at) for uid, xp, week, name in rows],
        )
        await self.conn.commit()

    async def close_week(self, week: str) -> None:
        """Keep everyone's weekly XP as that week's result and start again from 0."""
        await self.conn.execute(
            "INSERT OR REPLACE INTO weekly_results (week, user_id, xp) "
            "SELECT ?, user_id, weekly_xp FROM levels WHERE weekly_xp > 0", (week,))
        await self.conn.execute("UPDATE levels SET weekly_xp = 0 WHERE weekly_xp <> 0")
        await self.conn.commit()

    async def weekly_tops(self) -> dict[str, set[int]]:
        """Who had the most XP in each finished week."""
        tops: dict[str, set[int]] = {}
        async with self.conn.execute(
            "SELECT week, user_id FROM weekly_results r "
            "WHERE xp = (SELECT MAX(xp) FROM weekly_results WHERE week = r.week)"
        ) as cur:
            for row in await cur.fetchall():
                tops.setdefault(row["week"], set()).add(row["user_id"])
        return tops

    async def week_results(self, week: str) -> list[aiosqlite.Row]:
        """A finished week's rows, shaped like the levels table."""
        async with self.conn.execute(
            "SELECT r.user_id, r.xp AS weekly_xp, COALESCE(l.xp, 0) AS xp FROM weekly_results r "
            "LEFT JOIN levels l ON l.user_id = r.user_id WHERE r.week = ?", (week,)
        ) as cur:
            return list(await cur.fetchall())

    async def latest_club_events(self, kind: str, players: list[str]) -> dict[str, tuple[str, float]]:
        """{player tag: (club tag, time)} of each player's latest event of this kind."""
        if not players:
            return {}
        marks = ",".join("?" * len(players))
        # SQLite fills the bare club_tag from the row that has the MAX(at).
        async with self.conn.execute(
            f"SELECT player_tag, club_tag, MAX(at) AS at FROM club_events "
            f"WHERE kind = ? AND player_tag IN ({marks}) GROUP BY player_tag",
            (kind, *players),
        ) as cur:
            return {row["player_tag"]: (row["club_tag"], row["at"]) for row in await cur.fetchall()}

    # -- sticky messages ------------------------------------------------

    async def upsert_sticky(
        self,
        *,
        guild_id: int,
        channel_id: int,
        content: str,
        style: str,
        image_url: str | None,
        every_messages: int,
        after_seconds: int,
        last_message_id: int,
        last_posted_at: float,
        created_by: int,
        image_file: str | None = None,
    ) -> None:
        await self.conn.execute(
            "INSERT INTO sticky_messages "
            "(guild_id, channel_id, content, style, image_url, image_file, every_messages, "
            "after_seconds, last_message_id, last_posted_at, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(channel_id) DO UPDATE SET "
            "guild_id = excluded.guild_id, content = excluded.content, "
            "style = excluded.style, image_url = excluded.image_url, "
            "image_file = excluded.image_file, active = 1, "
            "every_messages = excluded.every_messages, after_seconds = excluded.after_seconds, "
            "message_count = 0, last_message_id = excluded.last_message_id, "
            "last_posted_at = excluded.last_posted_at, created_by = excluded.created_by, "
            "updated_at = datetime('now')",
            (
                guild_id,
                channel_id,
                content,
                style,
                image_url,
                image_file,
                every_messages,
                after_seconds,
                last_message_id,
                last_posted_at,
                created_by,
            ),
        )
        await self.conn.commit()

    async def all_sticky_channel_ids(self) -> set[int]:
        async with self.conn.execute("SELECT channel_id FROM sticky_messages") as cur:
            return {row["channel_id"] for row in await cur.fetchall()}

    async def get_sticky(self, channel_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT * FROM sticky_messages WHERE channel_id = ?", (channel_id,)
        ) as cur:
            return await cur.fetchone()

    async def list_stickies(self, guild_id: int) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM sticky_messages WHERE guild_id = ? "
            "ORDER BY active DESC, channel_id",
            (guild_id,),
        ) as cur:
            return list(await cur.fetchall())

    async def set_sticky_active(self, channel_id: int, active: bool) -> int:
        cur = await self.conn.execute(
            "UPDATE sticky_messages SET active = ?, message_count = 0, "
            "updated_at = datetime('now') WHERE channel_id = ?",
            (int(active), channel_id),
        )
        await self.conn.commit()
        return cur.rowcount

    async def set_sticky_speed(
        self, channel_id: int, every_messages: int, after_seconds: int
    ) -> int:
        cur = await self.conn.execute(
            "UPDATE sticky_messages SET every_messages = ?, after_seconds = ?, "
            "message_count = 0, updated_at = datetime('now') WHERE channel_id = ?",
            (every_messages, after_seconds, channel_id),
        )
        await self.conn.commit()
        return cur.rowcount

    async def set_sticky_message_count(self, channel_id: int, count: int) -> None:
        await self.conn.execute(
            "UPDATE sticky_messages SET message_count = ? WHERE channel_id = ?",
            (count, channel_id),
        )
        await self.conn.commit()

    async def mark_sticky_posted(
        self, channel_id: int, message_id: int, posted_at: float
    ) -> None:
        await self.conn.execute(
            "UPDATE sticky_messages SET message_count = 0, last_message_id = ?, "
            "last_posted_at = ? WHERE channel_id = ?",
            (message_id, posted_at, channel_id),
        )
        await self.conn.commit()

    async def delete_sticky(self, channel_id: int) -> int:
        cur = await self.conn.execute(
            "DELETE FROM sticky_messages WHERE channel_id = ?", (channel_id,)
        )
        await self.conn.commit()
        return cur.rowcount

    # -- seeding ---------------------------------------------------------

    async def seed(self, bank: dict[str, Any]) -> tuple[int, int]:
        """Insert bank questions not already present. Historical (pre-used)
        entries are stored with used_at set so they can never be picked.
        Then purge unused questions in any retired category (so removing a
        category from the bank actually removes it from the live pool).
        Returns (inserted, retired) counts.
        """
        inserted = 0
        for q in bank.get("questions", []):
            cur = await self.conn.execute(
                "INSERT OR IGNORE INTO questions (id, category, question, options_json, style) "
                "VALUES (?, ?, ?, ?, ?)",
                (q["id"], q["category"], q["question"], json.dumps(q["options"]), q.get("style", "preference")),
            )
            inserted += cur.rowcount
        for q in bank.get("pre_used", []):
            await self.conn.execute(
                "INSERT OR IGNORE INTO questions (id, category, question, options_json, style, source, used_at) "
                "VALUES (?, ?, ?, ?, 'preference', 'history', ?)",
                (q["id"], q.get("category", "history"), q["question"], json.dumps(q.get("options", [])), q.get("used_at", utcnow())),
            )
        retired = 0
        for category in bank.get("retired_categories", []):
            cur = await self.conn.execute(
                "DELETE FROM questions WHERE category = ? AND used_at IS NULL", (category,)
            )
            retired += cur.rowcount
        await self.conn.commit()
        return inserted, retired

    # -- questions ---------------------------------------------------------

    async def unused_count(self) -> int:
        async with self.conn.execute(
            "SELECT COUNT(*) AS n FROM questions WHERE used_at IS NULL AND skipped = 0"
        ) as cur:
            return (await cur.fetchone())["n"]

    async def unused_by_category(self) -> dict[str, int]:
        async with self.conn.execute(
            "SELECT category, COUNT(*) AS n FROM questions "
            "WHERE used_at IS NULL AND skipped = 0 GROUP BY category ORDER BY n DESC"
        ) as cur:
            return {row["category"]: row["n"] for row in await cur.fetchall()}

    async def recent_categories(self, n: int = 2) -> list[str]:
        async with self.conn.execute(
            "SELECT q.category FROM polls p JOIN questions q ON q.id = p.question_id "
            "ORDER BY p.posted_at DESC LIMIT ?",
            (n,),
        ) as cur:
            return [row["category"] for row in await cur.fetchall()]

    async def pick_random_unused(self, exclude_categories: list[str]) -> aiosqlite.Row | None:
        """Random unused question, avoiding recently used categories when possible."""
        placeholders = ",".join("?" for _ in exclude_categories)
        base = "SELECT * FROM questions WHERE used_at IS NULL AND skipped = 0"
        if exclude_categories:
            query = f"{base} AND category NOT IN ({placeholders}) ORDER BY RANDOM() LIMIT 1"
            async with self.conn.execute(query, exclude_categories) as cur:
                row = await cur.fetchone()
            if row:
                return row
        async with self.conn.execute(f"{base} ORDER BY RANDOM() LIMIT 1") as cur:
            return await cur.fetchone()

    async def get_question(self, question_id: str) -> aiosqlite.Row | None:
        async with self.conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)) as cur:
            return await cur.fetchone()

    async def mark_used(self, question_id: str) -> None:
        await self.conn.execute(
            "UPDATE questions SET used_at = ? WHERE id = ?", (utcnow(), question_id)
        )
        await self.conn.commit()

    async def mark_skipped(self, question_id: str) -> None:
        await self.conn.execute("UPDATE questions SET skipped = 1 WHERE id = ?", (question_id,))
        await self.conn.commit()

    async def add_question(
        self, question_id: str, category: str, question: str, options: list[str], added_by: int
    ) -> None:
        await self.conn.execute(
            "INSERT INTO questions (id, category, question, options_json, style, source, added_by) "
            "VALUES (?, ?, ?, ?, 'preference', 'manual', ?)",
            (question_id, category, question, json.dumps(options), added_by),
        )
        await self.conn.commit()

    async def question_exists(self, text: str) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM questions WHERE lower(question) = lower(?)", (text,)
        ) as cur:
            return await cur.fetchone() is not None

    # -- polls ---------------------------------------------------------

    async def record_poll(
        self, question_id: str, message_id: int, channel_id: int, posted_at: str, closes_at: str
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO polls (question_id, message_id, channel_id, posted_at, closes_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (question_id, message_id, channel_id, posted_at, closes_at),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def finalize_poll(
        self, poll_id: int, total_votes: int, winner_option: str | None, results: dict[str, int]
    ) -> None:
        await self.conn.execute(
            "UPDATE polls SET total_votes = ?, winner_option = ?, results_json = ?, finalized = 1 "
            "WHERE id = ?",
            (total_votes, winner_option, json.dumps(results), poll_id),
        )
        await self.conn.commit()

    async def unfinalized_polls(self) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM polls WHERE finalized = 0 AND message_id IS NOT NULL"
        ) as cur:
            return list(await cur.fetchall())

    async def poll_history(self, limit: int = 10) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT p.*, q.question, q.category FROM polls p "
            "JOIN questions q ON q.id = p.question_id "
            "ORDER BY p.posted_at DESC LIMIT ?",
            (limit,),
        ) as cur:
            return list(await cur.fetchall())

    async def polls_since(self, iso_ts: str) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT p.*, q.question, q.category FROM polls p "
            "JOIN questions q ON q.id = p.question_id "
            "WHERE p.posted_at >= ? AND p.finalized = 1 ORDER BY p.posted_at",
            (iso_ts,),
        ) as cur:
            return list(await cur.fetchall())

    async def stats(self) -> dict[str, Any]:
        async with self.conn.execute(
            "SELECT COUNT(*) AS posted, AVG(total_votes) AS avg_votes "
            "FROM polls WHERE finalized = 1"
        ) as cur:
            overall = dict(await cur.fetchone())
        async with self.conn.execute(
            "SELECT COUNT(*) AS ties FROM polls WHERE finalized = 1 AND winner_option IS NULL"
        ) as cur:
            overall["ties"] = (await cur.fetchone())["ties"]
        async with self.conn.execute(
            "SELECT q.category, AVG(p.total_votes) AS avg_votes, COUNT(*) AS n "
            "FROM polls p JOIN questions q ON q.id = p.question_id "
            "WHERE p.finalized = 1 GROUP BY q.category ORDER BY avg_votes DESC"
        ) as cur:
            overall["by_category"] = [dict(r) for r in await cur.fetchall()]
        return overall

    # -- tournaments ---------------------------------------------------------

    async def create_tournament(
        self, name: str, game: str, guild_id: int, channel_id: int, created_by: int,
        mode: str = "solo", team_size: int = 1, fmt: str = "single_elim",
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO tournaments (name, game, guild_id, channel_id, created_by, created_at, "
            "mode, team_size, format) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, game, guild_id, channel_id, created_by, utcnow(), mode, team_size, fmt),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def get_tournament(self, tid: int) -> aiosqlite.Row | None:
        async with self.conn.execute("SELECT * FROM tournaments WHERE id = ?", (tid,)) as cur:
            return await cur.fetchone()

    async def get_tournament_by_message(self, message_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT * FROM tournaments WHERE message_id = ?", (message_id,)
        ) as cur:
            return await cur.fetchone()

    async def latest_active_tournament(self, guild_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT * FROM tournaments WHERE guild_id = ? AND status IN ('open', 'running') "
            "ORDER BY id DESC LIMIT 1",
            (guild_id,),
        ) as cur:
            return await cur.fetchone()

    async def list_tournaments(self, guild_id: int, limit: int = 10) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM tournaments WHERE guild_id = ? ORDER BY id DESC LIMIT ?",
            (guild_id, limit),
        ) as cur:
            return list(await cur.fetchall())

    async def open_tournaments(self) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM tournaments WHERE status = 'open' AND message_id IS NOT NULL"
        ) as cur:
            return list(await cur.fetchall())

    async def set_tournament_message(self, tid: int, message_id: int) -> None:
        await self.conn.execute(
            "UPDATE tournaments SET message_id = ? WHERE id = ?", (message_id, tid)
        )
        await self.conn.commit()

    async def set_tournament_status(self, tid: int, status: str) -> None:
        await self.conn.execute("UPDATE tournaments SET status = ? WHERE id = ?", (status, tid))
        await self.conn.commit()

    async def set_tournament_mode(self, tid: int, mode: str) -> None:
        await self.conn.execute("UPDATE tournaments SET mode = ? WHERE id = ?", (mode, tid))
        await self.conn.commit()

    async def set_tournament_bracket(self, tid: int, size: int, rounds: int) -> None:
        await self.conn.execute(
            "UPDATE tournaments SET bracket_size = ?, rounds = ?, status = 'running' WHERE id = ?",
            (size, rounds, tid),
        )
        await self.conn.commit()

    async def set_tournament_winner(self, tid: int, user_id: int) -> None:
        await self.conn.execute(
            "UPDATE tournaments SET winner_user_id = ?, status = 'finished' WHERE id = ?",
            (user_id, tid),
        )
        await self.conn.commit()

    # -- participants ---------------------------------------------------------

    async def add_participant(
        self, tid: int, user_id: int, display_name: str,
        team_id: int | None = None, is_captain: int = 0,
    ) -> bool:
        try:
            await self.conn.execute(
                "INSERT INTO participants (tournament_id, user_id, display_name, team_id, is_captain) "
                "VALUES (?, ?, ?, ?, ?)",
                (tid, user_id, display_name, team_id, is_captain),
            )
            await self.conn.commit()
            return True
        except aiosqlite.IntegrityError:
            return False

    async def is_registered(self, tid: int, user_id: int) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM participants WHERE tournament_id = ? AND user_id = ?", (tid, user_id)
        ) as cur:
            return await cur.fetchone() is not None

    async def assign_participant_team(
        self, tid: int, user_id: int, team_id: int, is_captain: int
    ) -> None:
        """Attach an already-registered solo participant to a team (scramble draw)."""
        await self.conn.execute(
            "UPDATE participants SET team_id = ?, is_captain = ? "
            "WHERE tournament_id = ? AND user_id = ?",
            (team_id, is_captain, tid, user_id),
        )
        await self.conn.commit()

    async def remove_participant(self, tid: int, user_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM participants WHERE tournament_id = ? AND user_id = ?", (tid, user_id)
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def get_participants(self, tid: int) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM participants WHERE tournament_id = ? ORDER BY seed IS NULL, seed, id",
            (tid,),
        ) as cur:
            return list(await cur.fetchall())

    async def set_participant_seed(self, tid: int, user_id: int, seed: int) -> None:
        await self.conn.execute(
            "UPDATE participants SET seed = ? WHERE tournament_id = ? AND user_id = ?",
            (seed, tid, user_id),
        )
        await self.conn.commit()

    async def participant_names(self, tid: int) -> dict[int, str]:
        return {p["user_id"]: p["display_name"] for p in await self.get_participants(tid)}

    # -- matches ---------------------------------------------------------

    async def insert_match(
        self, tid: int, match_no: int, rnd: int, pos: int,
        p1: int | None, p2: int | None, status: str, next_no: int | None, next_slot: int | None,
    ) -> None:
        await self.conn.execute(
            "INSERT INTO matches (tournament_id, match_no, round, pos, p1_user_id, p2_user_id, "
            "status, next_match_no, next_slot) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (tid, match_no, rnd, pos, p1, p2, status, next_no, next_slot),
        )
        await self.conn.commit()

    async def get_match(self, tid: int, match_no: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT * FROM matches WHERE tournament_id = ? AND match_no = ?", (tid, match_no)
        ) as cur:
            return await cur.fetchone()

    async def get_matches(self, tid: int) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM matches WHERE tournament_id = ? ORDER BY round, pos", (tid,)
        ) as cur:
            return list(await cur.fetchall())

    async def resolve_match(
        self, tid: int, match_no: int, winner_id: int, score: str | None = None
    ) -> None:
        await self.conn.execute(
            "UPDATE matches SET winner_user_id = ?, status = 'done', score = ? "
            "WHERE tournament_id = ? AND match_no = ?",
            (winner_id, score, tid, match_no),
        )
        await self.conn.commit()

    async def fill_match_slot(self, tid: int, match_no: int, slot: int, user_id: int) -> None:
        col = "p1_user_id" if slot == 1 else "p2_user_id"
        await self.conn.execute(
            f"UPDATE matches SET p1_user_id = CASE WHEN ? = 1 THEN ? ELSE p1_user_id END, "
            f"p2_user_id = CASE WHEN ? = 2 THEN ? ELSE p2_user_id END WHERE tournament_id = ? "
            f"AND match_no = ?",
            (slot, user_id, slot, user_id, tid, match_no),
        )
        # promote to ready once both slots are filled
        await self.conn.execute(
            "UPDATE matches SET status = 'ready' WHERE tournament_id = ? AND match_no = ? "
            "AND status = 'pending' AND p1_user_id IS NOT NULL AND p2_user_id IS NOT NULL",
            (tid, match_no),
        )
        await self.conn.commit()

    # -- teams (3v3 mode) ---------------------------------------------------------

    async def create_team(self, tid: int, name: str, captain_user_id: int) -> int:
        cur = await self.conn.execute(
            "INSERT INTO teams (tournament_id, name, captain_user_id) VALUES (?, ?, ?)",
            (tid, name, captain_user_id),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def get_team(self, tid: int, team_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT * FROM teams WHERE tournament_id = ? AND id = ?", (tid, team_id)
        ) as cur:
            return await cur.fetchone()

    async def get_teams(self, tid: int) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM teams WHERE tournament_id = ? ORDER BY seed IS NULL, seed, id", (tid,)
        ) as cur:
            return list(await cur.fetchall())

    async def team_of_user(self, tid: int, user_id: int) -> int | None:
        async with self.conn.execute(
            "SELECT team_id FROM participants WHERE tournament_id = ? AND user_id = ?",
            (tid, user_id),
        ) as cur:
            row = await cur.fetchone()
        return row["team_id"] if row else None

    async def team_member_ids(self, tid: int, team_id: int) -> list[int]:
        async with self.conn.execute(
            "SELECT user_id FROM participants WHERE tournament_id = ? AND team_id = ? "
            "ORDER BY is_captain DESC, id",
            (tid, team_id),
        ) as cur:
            return [r["user_id"] for r in await cur.fetchall()]

    async def team_members(self, tid: int, team_id: int) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM participants WHERE tournament_id = ? AND team_id = ? "
            "ORDER BY is_captain DESC, id",
            (tid, team_id),
        ) as cur:
            return list(await cur.fetchall())

    async def remove_team(self, tid: int, team_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM participants WHERE tournament_id = ? AND team_id = ?", (tid, team_id)
        )
        await self.conn.execute(
            "DELETE FROM teams WHERE tournament_id = ? AND id = ?", (tid, team_id)
        )
        await self.conn.commit()

    async def set_team_seed(self, tid: int, team_id: int, seed: int) -> None:
        await self.conn.execute(
            "UPDATE teams SET seed = ? WHERE tournament_id = ? AND id = ?", (seed, tid, team_id)
        )
        await self.conn.commit()

    async def team_names(self, tid: int) -> dict[int, str]:
        return {t["id"]: t["name"] for t in await self.get_teams(tid)}

    # -- giveaways ---------------------------------------------------------

    async def create_giveaway(
        self, *, prize: str, description: str | None, host_id: int, guild_id: int,
        channel_id: int, winners_count: int, required_roles: list[int], role_logic: str,
        bonus_role_id: int | None, bonus_entries: int, image_name: str | None,
        created_by: int, ends_at: str,
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO giveaways (prize, description, host_id, guild_id, channel_id, "
            "winners_count, required_roles, role_logic, bonus_role_id, bonus_entries, "
            "image_name, created_by, created_at, ends_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (prize, description, host_id, guild_id, channel_id, winners_count,
             json.dumps(required_roles), role_logic, bonus_role_id, bonus_entries,
             image_name, created_by, utcnow(), ends_at),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def get_giveaway(self, gid: int) -> aiosqlite.Row | None:
        async with self.conn.execute("SELECT * FROM giveaways WHERE id = ?", (gid,)) as cur:
            return await cur.fetchone()

    async def set_giveaway_message(self, gid: int, message_id: int) -> None:
        await self.conn.execute(
            "UPDATE giveaways SET message_id = ? WHERE id = ?", (message_id, gid)
        )
        await self.conn.commit()

    async def latest_active_giveaway(self, guild_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT * FROM giveaways WHERE guild_id = ? AND ended = 0 AND cancelled = 0 "
            "ORDER BY id DESC LIMIT 1",
            (guild_id,),
        ) as cur:
            return await cur.fetchone()

    async def latest_giveaway(self, guild_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT * FROM giveaways WHERE guild_id = ? ORDER BY id DESC LIMIT 1", (guild_id,)
        ) as cur:
            return await cur.fetchone()

    async def active_giveaways(self, guild_id: int) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM giveaways WHERE guild_id = ? AND ended = 0 AND cancelled = 0 "
            "ORDER BY ends_at",
            (guild_id,),
        ) as cur:
            return list(await cur.fetchall())

    async def unfinished_giveaways(self) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM giveaways WHERE ended = 0 AND cancelled = 0 AND message_id IS NOT NULL"
        ) as cur:
            return list(await cur.fetchall())

    async def end_giveaway(self, gid: int, winners: list[int]) -> None:
        await self.conn.execute(
            "UPDATE giveaways SET ended = 1, winners_json = ? WHERE id = ?",
            (json.dumps(winners), gid),
        )
        await self.conn.commit()

    async def cancel_giveaway(self, gid: int) -> None:
        await self.conn.execute("UPDATE giveaways SET cancelled = 1 WHERE id = ?", (gid,))
        await self.conn.commit()

    async def set_giveaway_winners(self, gid: int, winners: list[int]) -> None:
        await self.conn.execute(
            "UPDATE giveaways SET winners_json = ? WHERE id = ?", (json.dumps(winners), gid)
        )
        await self.conn.commit()

    async def has_entry(self, gid: int, user_id: int) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM giveaway_entries WHERE giveaway_id = ? AND user_id = ?", (gid, user_id)
        ) as cur:
            return await cur.fetchone() is not None

    async def add_entry(self, gid: int, user_id: int, entries: int) -> None:
        await self.conn.execute(
            "INSERT INTO giveaway_entries (giveaway_id, user_id, entries, joined_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(giveaway_id, user_id) DO UPDATE SET entries = excluded.entries",
            (gid, user_id, entries, utcnow()),
        )
        await self.conn.commit()

    async def remove_entry(self, gid: int, user_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM giveaway_entries WHERE giveaway_id = ? AND user_id = ?", (gid, user_id)
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def get_entry(self, gid: int, user_id: int) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT * FROM giveaway_entries WHERE giveaway_id = ? AND user_id = ?", (gid, user_id)
        ) as cur:
            return await cur.fetchone()

    async def giveaway_entries(self, gid: int) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM giveaway_entries WHERE giveaway_id = ?", (gid,)
        ) as cur:
            return list(await cur.fetchall())

    async def count_giveaway_entries(self, gid: int) -> int:
        async with self.conn.execute(
            "SELECT COUNT(*) AS n FROM giveaway_entries WHERE giveaway_id = ?", (gid,)
        ) as cur:
            return (await cur.fetchone())["n"]

    async def list_giveaways(self, guild_id: int, limit: int = 10) -> list[aiosqlite.Row]:
        async with self.conn.execute(
            "SELECT * FROM giveaways WHERE guild_id = ? ORDER BY id DESC LIMIT ?",
            (guild_id, limit),
        ) as cur:
            return list(await cur.fetchall())
