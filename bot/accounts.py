"""Linked Brawl Stars accounts: which roles and nickname a member should have.

Pure logic, no Discord. The rules are the ones BrawlTools followed in TPCD:
one trophy role (current trophies), one ranked role (best rank ever, not the
current one), the role of every TPCD club they're in, their position there,
and the nickname "TPCD² | name" in a club or just the name outside one.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping

from .clubs import CLUB_TAGS, ROLE_ORDER, clean_text, ranked_tier

VERIFY_LOG_CHANNEL = 1358002379550752804  # 📊│・verify-log
BRAWLTOOLS_BOT_ID = 917116868945379338
MANAGER_ROLE = 1284211247415562312

VERIFIED_ROLE = 1358006520209739826
UNVERIFIED_ROLE = 1364165733445275648
CLUB_ROLES = dict(zip(CLUB_TAGS, (
    1358000283157925919, 1358000362421878856, 1358000448250052648, 1358000710695911485,
    1358000849443623075, 1358000936886472746, 1358001065772978207,
)))
POSITION_ROLES = {
    "president": 1364159211193499688,
    "vicePresident": 1364159230306680832,
    "senior": 1364159252381438003,
}
TROPHY_ROLES = {  # minimum trophies -> role
    1_000: 1364144630794420255, 10_000: 1364145072194457610, 20_000: 1364145158391595089,
    30_000: 1364145363648516146, 40_000: 1364145504916865035, 50_000: 1364145591688368198,
    60_000: 1364145690262900746, 70_000: 1364145848812044352, 80_000: 1364145947847950416,
    90_000: 1364146057923137587, 100_000: 1364146171790229514, 120_000: 1500349353905098913,
    150_000: 1500349607773732986, 200_000: 1500349751596548217,
}
RANKED_ROLES = {
    "bronze": 1364147574210039808, "silver": 1364148268468146187, "gold": 1364148444540829766,
    "diamond": 1364148449154437211, "mythic": 1364148453147672586, "legendary": 1364148458293952584,
    "masters": 1364148462744109086, "pro": 1364151335401816134,
}
MANAGED_ROLES = frozenset(
    {VERIFIED_ROLE, UNVERIFIED_ROLE, *CLUB_ROLES.values(), *POSITION_ROLES.values(),
     *TROPHY_ROLES.values(), *RANKED_ROLES.values()}
)

# Profile icons everyone owns from these trophies on: id -> (trophies, what it looks like)
PROOF_ICONS = {
    28000000: (0, "white skull on blue"),
    28000003: (0, "Shelly"),
    28000001: (100, "white robot on orange"),
    28000002: (1_000, "white Spike on pink"),
    28000019: (2_500, "skull with a bandana on blue"),
    28000020: (4_000, "white star on orange"),
    28000021: (6_000, "white crown on green"),
}

NICK_LIMIT = 32
SUPERSCRIPT = "¹²³⁴⁵⁶⁷"
_PREFIX = re.compile(rf"^TPCD[{SUPERSCRIPT}]\s*\|\s*")
_TAG_CHARS = "0289PYLQGRJCUV"


def without_club(name: str) -> str:
    """'TPCD² | swat' -> 'swat'."""
    return _PREFIX.sub("", name) or name


@dataclass(frozen=True)
class Account:
    tag: str  # "#2PP0LLQG0"
    user_id: int
    name: str = ""
    nick_name: str = ""  # the in-game name their nickname was last made from
    trophies: int = 0
    ranked: int | None = None  # best rank ever, 1..22
    club: str = ""  # the TPCD club they're in, if any
    position: str = ""  # their role in that club
    source: str = "verify"  # verify, proof, staff or brawltools (imported)
    linked_at: float = 0
    checked_at: float = 0  # when their profile was last read, 0 = never


def parse_tag(text: str) -> str | None:
    """'2pp0llqg0', '#2PP0LLQGO' or a profile link -> '#2PP0LLQG0'."""
    raw = text.strip().rstrip("/").split("/")[-1].upper().replace("%23", "").lstrip("#").replace("O", "0")
    return f"#{raw}" if 3 <= len(raw) <= 14 and not raw.strip(_TAG_CHARS) else None


# -- keeping accounts up to date ---------------------------------------------


@dataclass(frozen=True)
class Placement:
    club: str
    position: str
    name: str
    trophies: int


def placements(clubs: Mapping[str, tuple[Mapping[str, Any], float]]) -> dict[str, Placement]:
    """player tag -> where they are, from the saved club snapshots. If someone
    shows up in two (one check failed), the newer snapshot wins."""
    out: dict[str, Placement] = {}
    for tag, (data, _) in sorted(clubs.items(), key=lambda kv: kv[1][1]):
        if tag not in CLUB_ROLES:
            continue
        for m in data["members"]:
            out[m["tag"]] = Placement(tag, m.get("role") or "member", m.get("name") or "", m.get("trophies") or 0)
    return out


def with_placement(account: Account, place: Placement) -> Account:
    return replace(account, club=place.club, position=place.position,
                   name=place.name or account.name, trophies=place.trophies)


def with_profile(account: Account, profile: Mapping[str, Any], now: float) -> Account:
    """Apply a player profile. It names the club but not the position, so a
    position we already know is kept while the club stays the same."""
    club = str((profile.get("club") or {}).get("tag") or "").lstrip("#")
    club = club if club in CLUB_ROLES else ""
    return replace(
        account,
        name=profile.get("name") or account.name,
        trophies=profile.get("trophies") or 0,
        ranked=max(profile.get("highestRanked") or 0, profile.get("ranked") or 0) or None,
        club=club,
        position=(account.position or "member") if club and club == account.club else "member" if club else "",
        checked_at=now,
    )


# -- what a member should have -------------------------------------------------


def main_account(accounts: Iterable[Account]) -> Account | None:
    """The one the nickname follows: in a TPCD club first, then most trophies."""
    return max(accounts, key=lambda a: (bool(a.club), a.trophies), default=None)


def wanted_roles(accounts: list[Account]) -> set[int]:
    if not accounts:
        return set()
    roles = {VERIFIED_ROLE} | {CLUB_ROLES[a.club] for a in accounts if a.club}
    top = max((a.position for a in accounts if a.club), key=lambda p: ROLE_ORDER.get(p, 0), default="")
    if top in POSITION_ROLES:
        roles.add(POSITION_ROLES[top])
    trophies = max(a.trophies for a in accounts)
    if steps := [need for need in TROPHY_ROLES if trophies >= need]:
        roles.add(TROPHY_ROLES[max(steps)])
    if tier := ranked_tier(max(a.ranked or 0 for a in accounts)):
        roles.add(RANKED_ROLES[tier[0]])
    return roles


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2  # how Discord counts emoji


def wanted_nick(current: str | None, accounts: list[Account], *, reset: bool = False,
                joined: bool = False) -> str | None:
    """The nickname to set, or None to leave it alone.

    A nickname made from an in-game name follows that name. One the member
    chose themselves is kept unless `reset`: a club prefix on it is corrected,
    and one is added only when they just `joined` a club and it fits. With no
    accounts, just the prefix comes off.
    """
    main = main_account(accounts)
    base = _PREFIX.sub("", current or "").strip()
    if main is None:
        return base if current and base and base != current else None
    name = _PREFIX.sub("", clean_text(main.name)).strip()
    if not reset and not current and not main.club:
        return None  # they cleared it, and there's no club to show
    ours = {n for a in accounts for raw in (a.name, a.nick_name) for n in (raw.strip(), clean_text(raw))}
    prefix = f"TPCD{SUPERSCRIPT[CLUB_TAGS.index(main.club)]} | " if main.club else ""
    if reset or not base or base in ours:
        base = name or base
    elif not _PREFIX.match(current or "") and not (joined and _units(prefix + base) <= NICK_LIMIT):
        return None
    if not base:
        return None
    while _units(prefix + base) > NICK_LIMIT:
        base = base[:-1]
    nick = prefix + base.rstrip()
    return nick if nick != current else None


def follows_game(nick: str | None, name: str) -> bool:
    """Whether a nickname is (still) just this in-game name."""
    return bool(nick) and _PREFIX.sub("", nick).strip() == _PREFIX.sub("", clean_text(name)).strip()


@dataclass(frozen=True)
class Plan:
    add: frozenset[int]
    remove: frozenset[int]
    nick: str | None

    def __bool__(self) -> bool:
        return bool(self.add or self.remove or self.nick)


def plan(has: Iterable[int], nick: str | None, accounts: list[Account], *, reset: bool = False,
         joined: bool = False) -> Plan:
    """What to change so a member's roles and nickname match their accounts."""
    has, want = set(has), wanted_roles(accounts)
    return Plan(frozenset(want - has), frozenset((has & MANAGED_ROLES) - want),
                wanted_nick(nick, accounts, reset=reset, joined=joined))


# -- proof and import ----------------------------------------------------------


def pick_icon(current: int | None, trophies: int) -> int:
    """A random icon this player owns and isn't using."""
    return secrets.choice([i for i, (need, _) in PROOF_ICONS.items() if need <= trophies and i != current])


_LOG_TAG = re.compile(rf"/(?:p|profile)/([{_TAG_CHARS}]+)")
_LOG_USER = re.compile(r"<@!?(\d+)>")
_LOG_NAME = re.compile(r"\[(.+?)\]\(https?://")


def read_verify_log(entries: Iterable[tuple[str, float]]) -> dict[str, tuple[int, str, float]]:
    """tag -> (user, in-game name, time) from BrawlTools' log, oldest first.

    "Verification completed" links a tag. "Member not found" means the member
    left and BrawlTools dropped the link. The last word on a tag wins.
    """
    links: dict[str, tuple[int, str, float]] = {}
    for text, at in entries:
        tag, user = _LOG_TAG.search(text), _LOG_USER.search(text)
        if not tag or not user:
            continue
        key, uid = f"#{tag[1]}", int(user[1])
        if "Verification completed" in text:
            name = _LOG_NAME.search(text)
            links[key] = (uid, name[1] if name else "", at)
        elif "synchronization failed" in text and links.get(key, (0,))[0] == uid:
            del links[key]
    return links
