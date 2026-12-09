"""Pure Brawl Stars club logic: no Discord, no network, no database."""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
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


def ranked_tier(ranked: int | None) -> tuple[str, str] | None:
    """16 -> ("legendary", "I"). None when unranked or unknown."""
    if not ranked or not 1 <= ranked <= 22:
        return None
    tier, division = divmod(ranked - 1, 3)
    name = TIERS[tier]
    return name, "" if name == "pro" else ("I", "II", "III")[division]


def clean_name(name: str) -> str:
    """Drop Supercell colour tags (<c6>..</c>) and line breaks."""
    return " ".join(re.sub(r"</?c\w*>", "", name or "").split()) or "?"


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
        description=clean_name(data.get("description") or ""),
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
