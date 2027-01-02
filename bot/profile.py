"""Player stats for /me, worked out from the BrawlTools API. No Discord."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from .clubs import clean_name

PRESTIGE_STEP = 1000  # a brawler gets a prestige level every 1,000 trophies
SEASON_GAP = 45 * 86400  # seasons last 4 to 5 weeks, so an older one isn't the last one
# What the API calls the trophy ladder and the Ranked mode.
LADDER, RANKED = "ranked", ("soloRanked", "teamRanked")


@dataclass(frozen=True)
class Brawler:
    id: int
    name: str
    trophies: int
    best: int
    prestige: int
    power: int = 11

    @property
    def to_prestige(self) -> int:
        return (self.prestige + 1) * PRESTIGE_STEP - self.trophies


@dataclass(frozen=True)
class Stats:
    tag: str
    name: str
    color: tuple[int, int, int]
    icon: int | None
    club: str
    badge: int | None
    trophies: int
    best_trophies: int
    prestige: int
    ranked: int | None
    elo: int
    best_ranked: int | None
    best_elo: int
    wins_3v3: int
    wins_duo: int
    wins_solo: int
    streak: int
    level: int
    since: int | None
    hours: int
    brawlers: tuple[Brawler, ...]  # most trophies first
    collection: tuple[tuple[str, int, int], ...]  # (what, have, out of)


@dataclass(frozen=True)
class Gains:
    """Trophies gained, None where there's nothing to compare with."""
    today: int | None = None
    week: int | None = None
    season: int | None = None
    last_season: int | None = None


def _name_color(raw: Any) -> tuple[int, int, int]:
    try:
        value = int(str(raw), 16)
    except ValueError:
        return 255, 255, 255
    return value >> 16 & 255, value >> 8 & 255, value & 255


def brawler_name(name: str) -> str:
    """'THUNDER FROGS' -> 'Thunder Frogs', '8-BIT' -> '8-Bit', 'R-T' stays."""
    return name if len(name) <= 3 and "-" in name else re.sub(r"[^\W\d_]+", lambda m: m[0].capitalize(), name)


def _collection(mine: list[Mapping[str, Any]], game: Iterable[Mapping[str, Any]]) -> tuple[tuple[str, int, int], ...]:
    """What they've unlocked. Extras only count for brawlers they have. The total
    is 0 when the brawler list couldn't be loaded."""
    known = {b["id"]: b for b in game}
    have = len(mine)

    def extras(key: str) -> int:
        return sum(len(b.get(key) or ()) for b in mine)

    def total(count) -> int:
        return sum(count(known[b["id"]]) for b in mine if b["id"] in known)

    rows = [
        ("Brawlers", have, sum(not b.get("locked") for b in known.values())),
        ("Power 11", sum(b.get("power") == 11 for b in mine), have),
        ("Prestige 1+", sum(bool(b.get("prestigeLevel")) for b in mine), have),
        ("Hypercharges", sum(bool(b.get("hyperCharges")) for b in mine), have),
        ("Star Powers", extras("starPowers"), total(lambda b: len(b.get("starPowers") or ()))),
        ("Gadgets", extras("gadgets"), total(lambda b: len(b.get("gadgets") or ()))),
        ("Gears", extras("gears"), total(lambda b: b.get("gearCount") or 0)),
        ("Buffies", sum(sum(map(bool, (b.get("buffies") or {}).values())) for b in mine),
         total(lambda b: len(b.get("buffies") or ()))),
    ]
    # The brawler list can lag behind a new release.
    return tuple((label, n, max(n, out_of) if out_of else 0) for label, n, out_of in rows)


def read_stats(tag: str, p: Mapping[str, Any], game: Iterable[Mapping[str, Any]]) -> Stats:
    def num(key: str) -> int:
        return int(p.get(key) or 0)

    raw = [b for b in p.get("brawlers") or () if b.get("id")]
    club = p.get("club") or {}
    return Stats(
        tag=tag, name=clean_name(p.get("name") or ""), color=_name_color(p.get("nameColor")),
        icon=(p.get("icon") or {}).get("id"),
        club=clean_name(club["name"]) if club.get("name") else "", badge=club.get("badgeId"),
        trophies=num("trophies"), best_trophies=max(num("highestTrophies"), num("trophies")),
        prestige=num("totalPrestigeLevel"),
        ranked=num("ranked") or None, elo=num("rankedPoints"),
        best_ranked=max(num("highestRanked"), num("ranked")) or None,
        best_elo=max(num("highestRankedPoints"), num("rankedPoints")),
        wins_3v3=num("3vs3Victories"), wins_duo=num("duoVictories"), wins_solo=num("soloVictories"),
        streak=num("highestWinStreak"), level=num("expLevel"), since=num("creationYear") or None,
        hours=round(float(p.get("playedHours") or 0)),
        brawlers=tuple(sorted(
            (Brawler(b["id"], brawler_name(b.get("name") or "?"), b.get("trophies") or 0,
                     max(b.get("highestTrophies") or 0, b.get("trophies") or 0), b.get("prestigeLevel") or 0,
                     b.get("power") or 1)
             for b in raw), key=lambda b: (-b.trophies, -b.best, b.name))),
        collection=_collection(raw, game),
    )


def season_gains(trophies: int, seasons: list[Mapping[str, Any]], now: float) -> tuple[int | None, int | None]:
    """(this season, last season) from the finished seasons, newest first."""
    if not seasons or now - (seasons[0].get("timestamp") or 0) > SEASON_GAP:
        return None, None
    last = seasons[0]
    return trophies - last["trophyEnd"], last.get("push")


def season_label(season: Mapping[str, Any]) -> str:
    """Seasons end on the first Thursday of a month, so two weeks earlier is
    the month most of it was played in."""
    end = datetime.fromtimestamp(season["timestamp"], timezone.utc)
    return f"{end - timedelta(days=14):%b}"


def near_prestige(stats: Stats, limit: int = 6) -> list[Brawler]:
    """The brawlers that need the fewest trophies for their next prestige level."""
    return sorted((b for b in stats.brawlers if b.to_prestige > 0), key=lambda b: b.to_prestige)[:limit]


# -- battles ---------------------------------------------------------------------


@dataclass(frozen=True)
class Fight:
    at: float
    mode: str
    map: str
    brawler: str
    won: bool | None  # None is a draw
    place: int | None  # Showdown only
    change: int | None  # trophies, None outside the trophy ladder
    star: bool
    ranked: bool


def mode_name(mode: str) -> str:
    """'brawlBall' -> 'Brawl Ball', 'basketBrawl2V2' -> 'Basket Brawl 2v2'."""
    words = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[a-z]{2})(?=[0-9])", " ", mode or "").strip()
    words = re.sub(r"(?<=[0-9])V(?=[0-9])", "v", words)
    return words[:1].upper() + words[1:] if words else "Unknown mode"


def read_battles(tag: str, items: Iterable[Mapping[str, Any]]) -> list[Fight]:
    """Battles newest first, without friendly games and ones we can't read."""
    fights = []
    for item in items:
        battle, event = item.get("battle") or {}, item.get("event") or {}
        if battle.get("type") in ("friendly", "tournament"):
            continue
        sides = battle.get("teams") or [battle.get("players") or []]
        me = next((p for side in sides for p in side if p.get("tag") == tag), None)
        try:
            at = datetime.strptime(item["battleTime"], "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=timezone.utc).timestamp()
        except (KeyError, ValueError):
            continue
        if me is None:
            continue
        # Duels list three brawlers instead of one.
        used = [me["brawler"]] if me.get("brawler") else me.get("brawlers") or []
        change = battle.get("trophyChange")
        if change is None and me.get("brawlers"):
            changes = [b["trophyChange"] for b in me["brawlers"] if b.get("trophyChange") is not None]
            change = sum(changes) if changes else None
        if change is None and battle.get("type") == LADDER:
            change = 0
        place = battle.get("rank")
        if battle.get("result"):
            won = {"victory": True, "defeat": False}.get(battle["result"])
        elif place is not None:
            # Showdown has places, not winners: gaining trophies is a win.
            won = change > 0 if change else place <= len(sides if battle.get("teams") else sides[0]) // 2
        else:
            continue
        fights.append(Fight(
            at=at, mode=mode_name(event.get("mode") or battle.get("mode") or ""), map=event.get("map") or "",
            brawler=", ".join(brawler_name(b.get("name") or "?") for b in used) or "?", won=won, place=place,
            change=change, star=(battle.get("starPlayer") or {}).get("tag") == tag,
            ranked=battle.get("type") in RANKED,
        ))
    return sorted(fights, key=lambda f: -f.at)


@dataclass(frozen=True)
class Record:
    wins: int
    losses: int
    draws: int
    trophies: int
    stars: int
    brawlers: list[tuple[str, int, int]]  # (name, wins, games), most played first


def sum_up(fights: list[Fight]) -> Record:
    games: Counter[str] = Counter()
    wins: dict[str, int] = defaultdict(int)
    for f in fights:
        games[f.brawler] += 1
        wins[f.brawler] += f.won is True
    return Record(
        wins=sum(f.won is True for f in fights), losses=sum(f.won is False for f in fights),
        draws=sum(f.won is None for f in fights), trophies=sum(f.change or 0 for f in fights),
        stars=sum(f.star for f in fights),
        brawlers=sorted(((n, wins[n], g) for n, g in games.items()), key=lambda r: (-r[2], -r[1], r[0])),
    )
