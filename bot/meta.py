"""Maps in rotation and what to play on them, from BrawlTools' win rates. No Discord."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .profile import PRESTIGE_STEP, Brawler, Stats

MIN_POWER = 9  # below this a brawler is too weak to suggest
SUGGESTIONS, PER_MAP = 6, 2
CLOSE = 300  # trophies from the next prestige that count as close


@dataclass(frozen=True)
class Pick:
    id: int
    name: str
    rate: float


@dataclass(frozen=True)
class GameMap:
    slot: int
    mode: str
    name: str
    icon: str
    image: str
    starts: int
    ends: int
    high: tuple[Pick, ...]  # best brawlers at high trophies
    low: tuple[Pick, ...]  # and at low trophies


@dataclass(frozen=True)
class Suggestion:
    brawler: Brawler
    map: GameMap
    rate: float


def _picks(raw: Any) -> tuple[Pick, ...]:
    picks = [Pick(p["brawlerId"], p.get("brawlerName") or "?", float(p.get("winRate") or 0))
             for p in raw or () if p.get("brawlerId")]
    return tuple(sorted(picks, key=lambda p: -p.rate))


def read_maps(raw: Any, now: float) -> list[GameMap]:
    """One of the two lists in /events, without events that are over."""
    maps = []
    for e in raw or ():
        mode = (e.get("gameMode") or [{}])[0]
        if (e.get("endTime") or 0) <= now:
            continue
        maps.append(GameMap(
            slot=e.get("slotId") or 0, mode=e.get("mode") or mode.get("name") or "?", name=e.get("mapName") or "?",
            icon=mode.get("imageUrl") or "", image=e.get("mapUrl") or "", starts=int(e.get("startTime") or 0),
            ends=int(e["endTime"]), high=_picks(e.get("winRateHigh")), low=_picks(e.get("winRateLow"))))
    return maps


def _rate(b: Brawler, m: GameMap) -> float | None:
    """This brawler's win rate on a map, if it's one of the best there. The
    list for players around their trophies goes first."""
    lists = (m.high, m.low) if b.trophies >= PRESTIGE_STEP else (m.low, m.high)
    return next((p.rate for picks in lists for p in picks if p.id == b.id), None)


def suggest(stats: Stats, maps: list[GameMap], goal: str = "wins") -> list[Suggestion]:
    """Which of their own brawlers to play right now. 'wins' is simply the best
    win rates, 'prestige' the brawlers that are close to their next prestige."""
    mine = [b for b in stats.brawlers if b.power >= MIN_POWER]
    options = sorted((Suggestion(b, m, rate) for b in mine for m in maps if (rate := _rate(b, m)) is not None),
                     key=lambda s: (-s.rate, s.brawler.name))
    if goal == "prestige":
        options = sorted((s for s in options if 0 < s.brawler.to_prestige <= CLOSE),
                         key=lambda s: (s.brawler.to_prestige, -s.rate))
    chosen: list[Suggestion] = []
    for s in options:
        if all(c.brawler.id != s.brawler.id for c in chosen) and (
                goal == "prestige" or sum(c.map.slot == s.map.slot for c in chosen) < PER_MAP):
            chosen.append(s)
    return chosen[:SUGGESTIONS]
