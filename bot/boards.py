"""Brawl Stars leaderboards across the seven clubs. Pure logic, no Discord."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .clubs import CLUB_TAGS, PERIODS, clean_name

# board -> (menu label, what it is)
BOARDS = {
    "trophies": ("Trophies", "Most trophies right now"),
    "ranked": ("Ranked", "Highest rank this season"),
    "day": ("Push today", "Trophies gained since midnight"),
    "week": ("Push this week", "Trophies gained since Monday"),
    "month": ("Push this month", "Trophies gained since the 1st"),
}
PUSHES = tuple(PERIODS)  # day, week, month


@dataclass(frozen=True)
class Entry:
    tag: str
    name: str
    club: str  # club tag
    trophies: int
    ranked: int = 0
    elo: int = 0
    gain: int = 0
    new: bool = False  # joined during the period, so the gain isn't for all of it


def club_members(snapshots: Mapping[str, tuple[Mapping[str, Any], float]]) -> list[tuple[str, Mapping[str, Any]]]:
    """(club, member) for everyone. Someone who just moved can be in two
    snapshots for a few minutes, then the newer one counts."""
    found: dict[str, tuple[str, Mapping[str, Any]]] = {}
    for club, (data, _) in sorted(snapshots.items(), key=lambda kv: kv[1][1]):
        if club in CLUB_TAGS:
            found.update((m["tag"], (club, m)) for m in data["members"])
    return list(found.values())


def build_board(
    board: str,
    snapshots: Mapping[str, tuple[Mapping[str, Any], float]],
    *,
    ranked: Mapping[str, int | None] = {},
    elo: Mapping[str, int | None] = {},
    firsts: Mapping[str, tuple[str, str, int]] = {},
    since: str = "",
) -> list[Entry]:
    """Everyone who belongs on this board, best first.

    firsts maps a player to their first saved (day, club, trophies) on or after
    `since`, an ISO date; only the push boards need them.
    """
    rows = []
    for club, m in club_members(snapshots):
        tag, trophies = m["tag"], m.get("trophies") or 0
        day, _, start = firsts.get(tag, (since, "", trophies))
        rows.append(Entry(tag, clean_name(m.get("name") or ""), club, trophies, ranked.get(tag) or 0,
                          elo.get(tag) or 0, trophies - start, day > since))
    if board == "trophies":
        return sorted(rows, key=lambda e: (-e.trophies, e.tag))
    if board == "ranked":
        return sorted((e for e in rows if e.ranked), key=lambda e: (-e.ranked, -e.elo, -e.trophies, e.tag))
    return sorted((e for e in rows if e.gain > 0), key=lambda e: (-e.gain, -e.trophies, e.tag))
