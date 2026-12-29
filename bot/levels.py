"""Chat levels, matching AmariBot so imported XP carries over exactly.

Amari's own XP calculator: reaching level L takes 20 * (L - 1)^2 + 35 total
XP, and each message gives 1 XP with an 8 second cooldown. TPCD's level
roles stack: members keep every reward up to their level.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

TPCD_GUILD_ID = 1265581954049380394
XP_PER_MESSAGE = 1
COOLDOWN = 8.0  # seconds between messages that earn XP

# level -> role, as set up in Amari (• Novice¹ ... • Celestial²⁵)
REWARD_ROLES = {
    1: 1265725334813278230,
    3: 1357976133777227836,
    5: 1266670723263496273,
    7: 1265725585465020578,
    10: 1265725775043100824,
    15: 1265726005520367616,
    20: 1265725849542328420,
    25: 1265726155592568922,
}


LEVELS_CHANNEL = 1284190366534471821  # 📈〡・levels

# Level-up messages for reward levels, from TPCD's Amari setup (lightly reworded).
# {user} is the member's mention, {reward} the role's.
REWARD_MESSAGES = {
    1: "Welcome to the journey, {user}!\n"
       "You just reached **Level 1** and earned the title {reward}.\n"
       "This is your first step in the TPCD community. Keep going and stay active!",
    3: "Nice progress, {user}!\n"
       "You've leveled up to **Level 3** and claimed the title {reward}.\n"
       "You're getting the hang of things. Keep chatting and climbing!",
    5: "Well done, {user}!\n"
       "You've reached **Level 5** and earned the title {reward}.\n"
       "Your consistency is showing, and there's plenty more ahead.",
    7: "You're rising fast, {user}!\n"
       "**Level 7** unlocks the rank {reward}.\n"
       "Few make it this far. Keep pushing!",
    10: "Impressive work, {user}.\n"
        "You've hit **Level 10** and earned the title {reward}.\n"
        "That's a big milestone, and your dedication shows.",
    15: "Outstanding, {user}!\n"
        "You've climbed to **Level 15** and gained the title {reward}.\n"
        "Your presence is felt all over the server. Keep it up!",
    20: "Salute to you, {user}!\n"
        "You're now **Level 20**, officially a {reward}.\n"
        "That's serious commitment. The top is close.",
    25: "Legendary, {user}.\n"
        "You've reached **Level 25** and the highest rank, {reward}.\n"
        "This level is for the most dedicated. Thank you for being part of TPCD.",
}


def xp_for_level(level: int) -> int:
    """Total XP needed to reach a level."""
    return 0 if level <= 0 else 20 * (level - 1) ** 2 + 35


def level_for_xp(xp: int) -> int:
    if xp < 35:
        return 0
    return 1 + math.isqrt((xp - 35) // 20)


def reward_roles(level: int) -> list[int]:
    """Every reward role a member at this level should have."""
    return [role for need, role in REWARD_ROLES.items() if need <= level]


def top_reward(level: int) -> int | None:
    roles = reward_roles(level)
    return roles[-1] if roles else None


def next_reward(level: int) -> tuple[int, int] | None:
    """(level, role) of the next reward above this level."""
    return next(((need, role) for need, role in REWARD_ROLES.items() if need > level), None)


@dataclass(frozen=True)
class Imported:
    rows: list[tuple[int, int, int, str]]  # (user id, xp, weekly xp, name)
    skipped: int  # rows that weren't readable
    level_mismatches: int  # Amari's level disagreed with the formula


def parse_amari(entries: Iterable[Any]) -> Imported:
    """Rows from Amari's public leaderboard API, deduplicated by user."""
    seen: dict[int, tuple[int, int, int, str]] = {}
    skipped = mismatches = 0
    for e in entries:
        try:
            uid, xp = int(e["id"]), int(e["exp"])
            weekly = int(e.get("weeklyExp") or 0)
        except (KeyError, TypeError, ValueError):
            skipped += 1
            continue
        if uid <= 0 or xp < 0 or weekly < 0:
            skipped += 1
            continue
        if "level" in e and e["level"] != level_for_xp(xp):
            mismatches += 1
        seen[uid] = (uid, xp, weekly, str(e.get("username") or "")[:100])
    return Imported(list(seen.values()), skipped, mismatches)


def ranked(rows: Iterable[Mapping[str, Any]], present: set[int], key: str = "xp") -> list[Mapping[str, Any]]:
    """Rows of people still in the server with some XP, highest first."""
    return sorted(
        (r for r in rows if r["user_id"] in present and r[key] > 0),
        key=lambda r: (-r[key], r["user_id"]),
    )


def podium(board: Iterable[Mapping[str, Any]], key: str = "weekly_xp",
           places: int = 3) -> list[tuple[int, Mapping[str, Any]]]:
    """(place, row) for the top places of a ranked board. Equal XP shares a place."""
    out: list[tuple[int, Mapping[str, Any]]] = []
    for i, row in enumerate(board, 1):
        place = out[-1][0] if out and out[-1][1][key] == row[key] else i
        if place > places:
            break
        out.append((place, row))
    return out
