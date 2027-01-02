"""Pure Brawl Stars club logic: no Discord, no network, no database."""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time as dt_time, timedelta, tzinfo
from typing import Any, Iterable, Mapping

# The seven TPCD clubs, in the order they are shown.
CLUB_TAGS = (
    "2C8GP9GR2",  # TPCD
    "29C0G2GGG",  # TPCD²
    "2PJC2RQ0U",  # TPCD³
    "2YL29PCVP",  # TPCD⁴
    "2VL0VPLVR",  # TPCD⁵
    "2VRYYU9U9",  # TPCD⁶
    "2VVRPGJVR",  # TPCD⁷
)
CLUB_SIZE = 30

# The API's `ranked` is 1..22: three divisions per tier, then Pro on its own.
TIERS = ("bronze", "silver", "gold", "diamond", "mythic", "legendary", "masters", "pro")
TYPE_LABELS = {"open": "Open", "inviteOnly": "Invite only", "closed": "Closed"}
ROLE_LABELS = {
    "member": "Member", "senior": "Senior", "vicePresident": "Vice President", "president": "President",
}
ROLE_ORDER = {"member": 0, "senior": 1, "vicePresident": 2, "president": 3}
# A join counts as a move from another TPCD club if they left it this recently.
MOVE_WINDOW = 7 * 86400


def ranked_tier(ranked: int | None) -> tuple[str, str] | None:
    """16 -> ("legendary", "I"). None when unranked or unknown."""
    if not ranked or not 1 <= ranked <= 22:
        return None
    tier, division = divmod(ranked - 1, 3)
    name = TIERS[tier]
    return name, "" if name == "pro" else ("I", "II", "III")[division]


def clean_text(text: str) -> str:
    """Drop Supercell colour tags (<c6>..</c>) and line breaks."""
    return " ".join(re.sub(r"</?c\w*>", "", text or "").split())


def clean_name(name: str) -> str:
    return clean_text(name) or "?"


def short_number(n: int) -> str:
    """60000 -> 60k, 1707849 -> 1.71M, 950 -> 950."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}".removesuffix(".0") + "k"
    return str(n)


@dataclass(frozen=True)
class ClubSummary:
    tag: str
    name: str
    description: str
    type: str
    badge_id: int | None
    trophies: int
    required: int
    online: int
    members: list[dict[str, Any]]  # highest trophies first
    president: str
    vices: int
    seniors: int
    ranked_low: int | None
    ranked_high: int | None
    pig_wins: int
    pig_played: int

    @property
    def count(self) -> int:
        return len(self.members)

    @property
    def open_spots(self) -> int:
        return max(0, CLUB_SIZE - self.count)


def summarize(tag: str, data: Mapping[str, Any], ranked: Mapping[str, int | None]) -> ClubSummary:
    members = sorted(data["members"], key=lambda m: m.get("trophies") or 0, reverse=True)
    roles = Counter(m.get("role") for m in members)
    ranks = [r for m in members if ranked_tier(r := ranked.get(m["tag"]))]
    pig = data.get("megaPig") or {}
    return ClubSummary(
        tag=tag,
        name=clean_name(data["name"]),
        description=clean_text(data.get("description") or ""),
        type=data.get("type") or "",
        badge_id=data.get("badgeId"),
        trophies=data.get("trophies") or 0,
        required=data.get("requiredTrophies") or 0,
        online=data.get("online") or 0,
        members=members,
        president=next((clean_name(m["name"]) for m in members if m.get("role") == "president"), "?"),
        vices=roles["vicePresident"],
        seniors=roles["senior"],
        ranked_low=min(ranks, default=None),
        ranked_high=max(ranks, default=None),
        pig_wins=pig.get("totalWins") or 0,
        pig_played=pig.get("totalPlayed") or 0,
    )


def ranked_distribution(ranks: Iterable[int | None]) -> list[tuple[str, int]]:
    """Percent of ranked players per tier, best tier first, empty tiers left out."""
    counts = Counter(t[0] for r in ranks if (t := ranked_tier(r)))
    total = sum(counts.values())
    return [
        (tier, max(1, round(counts[tier] * 100 / total)))
        for tier in reversed(TIERS)
        if counts[tier]
    ]


def ranked_budget(
    missing: int,
    stale: int,
    *,
    remaining: int | None,
    seconds_to_reset: float,
    clubs: int,
    interval: int,
    margin: int = 20,
) -> int:
    """How many player lookups this cycle may spend.

    Club refreshes for the rest of the day are set aside first. Players we know
    nothing about may use everything left; refreshing known ones is spread
    evenly over the remaining cycles.
    """
    if remaining is None:
        return 0
    cycles = max(1, math.ceil(seconds_to_reset / interval))
    spare = max(0, remaining - clubs * cycles - margin)
    new = min(missing, spare)
    return new + min(stale, (spare - new) // cycles)


@dataclass(frozen=True)
class ClubEvent:
    """One change between two checks of a club.

    kind is join, leave, role (old/new hold roles), name, type, required or
    description (old/new hold the club setting).
    """

    club: str
    kind: str
    player: str = ""
    name: str = ""
    trophies: int = 0
    old: Any = None
    new: Any = None
    # join: the TPCD club they came from (this same club means a rejoin);
    # leave: the TPCD club they went to.
    other_club: str = ""
    joined_at: float | None = None  # leave: when we saw them join, if we did


@dataclass(frozen=True)
class ClubChanges:
    tag: str
    events: list[ClubEvent]
    since: float  # the previous successful check
    at: float


def diff_club(tag: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> list[ClubEvent]:
    """Everything that changed in a club between two API responses."""
    before = {m["tag"]: m for m in old.get("members") or []}
    after = {m["tag"]: m for m in new.get("members") or []}

    def member(kind: str, m: Mapping[str, Any], **kw: Any) -> ClubEvent:
        return ClubEvent(tag, kind, m["tag"], clean_name(m.get("name", "")), m.get("trophies") or 0, **kw)

    def by_trophies(tags: Iterable[str], source: Mapping[str, Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        return sorted((source[t] for t in tags), key=lambda m: m.get("trophies") or 0, reverse=True)

    events = [member("join", m, new=m.get("role")) for m in by_trophies(after.keys() - before.keys(), after)]
    events += [member("leave", m, old=m.get("role")) for m in by_trophies(before.keys() - after.keys(), before)]
    events += [
        member("role", m, old=before[t].get("role"), new=m.get("role"))
        for t, m in after.items()
        if t in before and before[t].get("role") != m.get("role")
    ]
    for key, kind, norm in (
        ("name", "name", clean_name),
        ("type", "type", str),
        ("requiredTrophies", "required", int),
        ("description", "description", clean_text),
    ):
        was, now = old.get(key), new.get(key)
        if was is None or now is None:
            continue  # missing from one response, not a real change
        if norm(was) != norm(now):
            events.append(ClubEvent(tag, kind, old=norm(was), new=norm(now)))
    return events


def link_moves(
    events: list[ClubEvent],
    prior_leaves: Mapping[str, tuple[str, float]],
    prior_joins: Mapping[str, tuple[str, float]],
    now: float,
) -> list[ClubEvent]:
    """Note where movers came from or went to, and how long leavers stayed.

    prior_leaves and prior_joins map a player tag to the club and time of that
    player's latest recorded leave or join, from before this check.
    """
    joined = {e.player: e.club for e in events if e.kind == "join"}
    left = {e.player: e.club for e in events if e.kind == "leave"}
    out = []
    for e in events:
        if e.kind == "join":
            source = left.get(e.player, "")
            if not source and e.player in prior_leaves:
                club, at = prior_leaves[e.player]
                if club == e.club or now - at < MOVE_WINDOW:
                    source = club
            e = replace(e, other_club=source)
        elif e.kind == "leave":
            since = prior_joins.get(e.player)
            e = replace(
                e,
                other_club=joined.get(e.player, ""),
                joined_at=since[1] if since and since[0] == e.club else None,
            )
        out.append(e)
    return out


def history_events(tag: str, items: Iterable[Mapping[str, Any]]) -> list[tuple[ClubEvent, float]]:
    """Joins, leaves and role changes from BrawlTools' club log, with their times."""
    out = []
    for item in items:
        data = item.get("data") or {}
        player = data.get("player") or {}
        at = item.get("timestamp")
        if not player.get("tag") or not at:
            continue
        base = dict(
            club=tag,
            player=player["tag"],
            name=clean_name(player.get("name", "")),
            trophies=player.get("trophies") or 0,
        )
        role = player.get("role")
        if item.get("type") == "members" and isinstance(data.get("joined"), bool):
            if data["joined"]:
                out.append((ClubEvent(kind="join", new=role, **base), float(at)))
            else:
                out.append((ClubEvent(kind="leave", old=role, **base), float(at)))
        elif item.get("type") == "role" and isinstance(role, dict) and role.get("old") and role.get("new"):
            out.append((ClubEvent(kind="role", old=role["old"], new=role["new"], **base), float(at)))
    return out


# Trophy progress days start at this hour, local time. Midnight means weeks
# run Monday 12 AM to Monday 12 AM.
REPORT_HOUR = 0
PERIODS = {"day": "today", "week": "this week", "month": "this month"}


def report_day(ts: float, tz: tzinfo) -> date:
    return (datetime.fromtimestamp(ts, tz) - timedelta(hours=REPORT_HOUR)).date()


def days_idle(history: list[tuple[str, int]], trophies: int, today: date) -> tuple[int, bool] | None:
    """(days since their trophies last changed, whether we saw that change).

    history is [(day, trophies at its first check)], oldest first. Without a
    change on record the number is how long we've been watching, so they've been
    idle at least that long. None without any record.
    """
    if not history:
        return None
    values = [*history, ("", trophies)]
    # Different from the next record means they played on that day.
    changed = [day for (day, n), (_, later) in zip(values, values[1:]) if n != later]
    return (today - date.fromisoformat(changed[-1] if changed else history[0][0])).days, bool(changed)


def day_start(day: date, tz: tzinfo) -> float:
    """When a report day begins, as a unix time."""
    return datetime.combine(day, dt_time(REPORT_HOUR), tz).timestamp()


def period_start(day: date, period: str) -> date:
    if period == "week":
        return day - timedelta(days=day.weekday())
    if period == "month":
        return day.replace(day=1)
    return day


@dataclass(frozen=True)
class Gain:
    tag: str
    name: str
    gain: int
    new: bool  # joined the club during the period


def trophy_gains(
    club: str,
    members: Iterable[Mapping[str, Any]],
    firsts: Mapping[str, tuple[str, str, int]],
    since: str,
) -> list[Gain]:
    """Trophies each current member gained, most first.

    firsts maps a player tag to their first saved (day, club, trophies) on or
    after `since` (an ISO date). Someone with no record yet, or whose first
    record is later or in another club, joined during the period.
    """
    gains = []
    for m in members:
        trophies = m.get("trophies") or 0
        first = firsts.get(m["tag"])
        if first is None:
            gain, new = 0, True
        else:
            day, was_in, start = first
            gain, new = trophies - start, day > since or was_in != club
        gains.append(Gain(m["tag"], clean_name(m.get("name", "")), gain, new))
    return sorted(gains, key=lambda g: g.gain, reverse=True)
