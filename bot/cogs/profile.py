"""/me and /stats: a player's Brawl Stars stats (replaces BrawlTools' /me).

The first page is an image; the menu under it switches to brawlers, recent
battles and trophies per season. Everything comes from the BrawlTools API.
Today's and this week's trophies use our own midnight records where we have
them, so they agree with /club progress.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, replace

import discord
from discord import app_commands
from discord.ext import commands

from ..accounts import Account, parse_tag, placements
from ..brawltools import ApiError, BrawlToolsClient
from ..clubs import ROLE_LABELS, period_start, report_day
from ..compare_card import render_compare_card
from ..config import config
from ..profile import (
    Fight, Gains, Stats, near_prestige, read_battles, read_stats, season_gains, season_label, sum_up,
)
from ..profile_card import render_profile_card, render_season_chart
from .club_overview import player_link
from .verification import ACCENT, API_DOWN, GAP, NONE, PanelButton, Refused, card

log = logging.getLogger(__name__)

PAGES = {
    "overview": ("Overview", "Trophies, ranked, wins and top brawlers"),
    "brawlers": ("Brawlers", "Most trophies, and who's close to prestige"),
    "battles": ("Recent battles", "Win rate and trophies over the last 25"),
    "seasons": ("Seasons", "Trophies gained each season"),
}
FRESH = 90  # seconds a loaded profile is reused, so flipping pages is free
SEASONS_FRESH = 3 * 3600  # finished seasons don't change
JUST_NOW = 15 * 60
LOOKUPS, LOOKUP_WINDOW = 12, 600  # new profiles per member, so nobody can burn the daily API quota
BRAWLERS_SHOWN, FIGHTS_SHOWN = 10, 8


@dataclass(frozen=True)
class Loaded:
    stats: Stats
    gains: Gains
    place: str  # their role in a TPCD club
    fights: list[Fight] | None  # None when the battle log couldn't be read
    seasons: list[dict]


def _signed(n: int) -> str:
    return f"+{n:,}" if n > 0 else f"{n:,}"


def _main(accounts: list[Account]) -> list[Account]:
    """The one to open first is the one with the most trophies."""
    return sorted(accounts, key=lambda a: -a.trophies)


# -- pages -----------------------------------------------------------------------


def brawlers_text(stats: Stats) -> str:
    if not stats.brawlers:
        return "No brawlers to show."
    lines = ["**Most trophies**"]
    for i, b in enumerate(stats.brawlers[:BRAWLERS_SHOWN], 1):
        best = f"{GAP}best {b.best:,}" if b.best > b.trophies else ""
        lines.append(f"{i}. **{b.name}**{GAP}{b.trophies:,}{best}")
    if close := near_prestige(stats):
        lines.append("\n**Closest to their next prestige**")
        lines += [f"- **{b.name}**{GAP}{b.to_prestige:,} trophies to prestige {b.prestige + 1}" for b in close]
    return "\n".join(lines)


def battles_text(fights: list[Fight] | None) -> str:
    if fights is None:
        return "The battle log isn't available right now. Try again in a minute."
    if not fights:
        return "No recent battles on record."
    r = sum_up(fights)
    decided = r.wins + r.losses
    head = [f"**{r.wins}** won", f"**{r.losses}** lost"]
    if r.draws:
        head.append(f"**{r.draws}** drawn")
    if decided:
        head.append(f"**{round(100 * r.wins / decided)}%** win rate")
    lines = [f"**Last {len(fights)} battles**", GAP.join(head)]
    more = []
    if any(f.change is not None for f in fights):
        more.append(f"**{_signed(r.trophies)}** trophies")
    if r.stars:
        more.append(f"Star player **{r.stars}** time{'s' if r.stars > 1 else ''}")
    if more:
        lines.append(GAP.join(more))

    lines.append("\n**Played most**")
    lines += [f"- **{name}**{GAP}{wins} of {games} won" for name, wins, games in r.brawlers[:4]]
    lines.append("\n**Latest**")
    for f in fights[:FIGHTS_SHOWN]:
        mark = "⚪" if f.won is None else "🟢" if f.won else "🔴"
        result = f"#{f.place} place" if f.place else "Won" if f.won else "Draw" if f.won is None else "Lost"
        if f.change:
            result += f" {_signed(f.change)}"
        where = f"{'Ranked ' if f.ranked else ''}{f.mode}" + (f", {f.map}" if f.map else "")
        lines.append(f"{mark} **{f.brawler}**{GAP}{result}{' ⭐' if f.star else ''}\n"
                     f"-# {where}{GAP}<t:{int(f.at)}:R>")
    return "\n".join(lines)


def season_bars(loaded: Loaded) -> list[tuple[str, int]]:
    """Oldest first, with the running season last."""
    bars = [(season_label(s), s.get("push") or 0) for s in reversed(loaded.seasons[:11])]
    if loaded.gains.season is not None:
        bars.append(("Now", loaded.gains.season))
    return bars


# -- menus -----------------------------------------------------------------------


class PageMenu(
    discord.ui.DynamicItem[discord.ui.Select],
    template=r"tpcd:me:(?P<owner>[0-9]+):(?P<tag>[0-9A-Z]+)",
):
    """Switches pages. Whoever ran the command changes the message itself,
    anyone else gets their own private copy."""

    def __init__(self, owner: int, tag: str, page: str = "overview") -> None:
        super().__init__(discord.ui.Select(
            custom_id=f"tpcd:me:{owner}:{tag.lstrip('#')}", placeholder="Choose your stats",
            options=[discord.SelectOption(label=label, value=key, description=about, default=key == page)
                     for key, (label, about) in PAGES.items()]))
        self.owner, self.tag = owner, f"#{tag.lstrip('#')}"

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select,
                             match: re.Match[str]) -> "PageMenu":
        return cls(int(match["owner"]), match["tag"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if cog := interaction.client.get_cog("Profile"):
            await cog.turn(interaction, self.owner, self.tag, interaction.data["values"][0])


class AccountMenu(
    discord.ui.DynamicItem[discord.ui.Select],
    template=r"tpcd:meacc:(?P<owner>[0-9]+):(?P<page>[a-z]+)",
):
    """Switches between a member's linked accounts."""

    def __init__(self, owner: int, page: str, accounts: list[Account] = (), tag: str = "") -> None:
        super().__init__(discord.ui.Select(
            custom_id=f"tpcd:meacc:{owner}:{page}", placeholder="Switch account",
            options=[discord.SelectOption(label=(a.name or a.tag)[:100], value=a.tag, default=a.tag == tag,
                                          description=f"{a.tag}, {a.trophies:,} trophies") for a in accounts]
            or [discord.SelectOption(label="-")]))
        self.owner, self.page = owner, page

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select,
                             match: re.Match[str]) -> "AccountMenu":
        return cls(int(match["owner"]), match["page"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if cog := interaction.client.get_cog("Profile"):
            await cog.turn(interaction, self.owner, interaction.data["values"][0], self.page)


class ProfileView(discord.ui.LayoutView):
    def __init__(self, loaded: Loaded, page: str, owner: int, accounts: list[Account]) -> None:
        super().__init__(timeout=None)
        stats, fights = loaded.stats, loaded.fights
        head = f"### {player_link(stats.name, stats.tag)}"
        if fights:
            head += f"\n-# Last battle <t:{int(fights[0].at)}:R>"
        box = discord.ui.Container(accent_color=ACCENT)
        icon = f"https://cdn.brawltools.net/player-icons/{stats.icon}.png" if stats.icon else None
        # The image already shows their icon.
        box.add_item(discord.ui.Section(head, accessory=discord.ui.Thumbnail(icon))
                     if icon and page in ("brawlers", "battles") else discord.ui.TextDisplay(head))
        if page == "overview":
            box.add_item(self._image("profile.png", f"{stats.trophies:,} trophies, {stats.prestige} prestige"))
        elif page == "brawlers":
            box.add_item(discord.ui.TextDisplay(brawlers_text(stats)))
        elif page == "battles":
            box.add_item(discord.ui.TextDisplay(battles_text(fights)))
        elif bars := season_bars(loaded):
            box.add_item(self._image("seasons.png", ", ".join(f"{label} {_signed(n)}" for label, n in bars)))
        else:
            box.add_item(discord.ui.TextDisplay("No finished seasons on record for this account yet."))
        box.add_item(discord.ui.TextDisplay("-# Stats from BrawlTools"))
        self.add_item(box)
        self.add_item(discord.ui.ActionRow(PageMenu(owner, stats.tag, page)))
        if len(accounts) > 1:
            self.add_item(discord.ui.ActionRow(AccountMenu(owner, page, accounts, stats.tag)))

    @staticmethod
    def _image(name: str, about: str) -> discord.ui.MediaGallery:
        return discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{name}", description=about[:256]))


# -- the cog ---------------------------------------------------------------------


class Profile(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._loaded: dict[str, tuple[float, Loaded]] = {}
        self._quick: dict[str, tuple[float, Stats]] = {}
        self._seasons: dict[str, tuple[float, list[dict]]] = {}
        self._art: dict[str, bytes] = {}
        self._game: tuple[float, list[dict]] = (0, [])
        self._lookups: dict[int, list[float]] = {}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(PageMenu, AccountMenu)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(PageMenu, AccountMenu)

    # -- loading -----------------------------------------------------------

    @property
    def api(self) -> BrawlToolsClient:
        clubs = self.bot.get_cog("ClubOverview")
        if clubs is None or clubs.api is None:
            raise Refused(API_DOWN)
        return clubs.api

    def accounts_of(self, user_id: int) -> list[Account]:
        cog = self.bot.get_cog("Verification")
        return _main(cog.of(user_id)) if cog else []

    def _shared_with(self, tag: str) -> list[Account]:
        """Every account of whoever linked this one."""
        cog = self.bot.get_cog("Verification")
        account = cog.links.get(tag) if cog else None
        return self.accounts_of(account.user_id) if account else []

    def allow(self, user_id: int) -> None:
        now = time.monotonic()
        recent = [t for t in self._lookups.get(user_id, ()) if now - t < LOOKUP_WINDOW]
        if len(recent) >= LOOKUPS:
            raise Refused("That's a lot of profiles in a short time. Try again in 10 minutes.")
        self._lookups[user_id] = [*recent, now]

    async def _fetch(self, user_id: int, tag: str) -> dict:
        self.allow(user_id)
        try:
            return await self.api.player(tag)
        except ApiError as e:
            if e.status == 404:
                raise Refused(f"No player has the tag `{tag}`. Check it in the game and try again.") from e
            log.warning("Profile: %s", e)
            raise Refused(API_DOWN) from e

    async def quick(self, user_id: int, tag: str) -> Stats:
        """Only the profile, for commands that don't show battles or seasons.
        Those cost history requests, and there are just 200 of them a day."""
        now = time.monotonic()
        self._quick = {k: v for k, v in self._quick.items() if now - v[0] < FRESH}
        if tag in self._loaded and now - self._loaded[tag][0] < FRESH:
            return self._loaded[tag][1].stats
        if tag not in self._quick:
            profile, game = await self._fetch(user_id, tag), await self.brawlers()
            self._quick[tag] = (time.monotonic(), read_stats(tag, profile, game))
        return self._quick[tag][1]

    async def load(self, user_id: int, tag: str, *, pictures: bool = False) -> Loaded:
        now = time.monotonic()
        self._loaded = {k: v for k, v in self._loaded.items() if now - v[0] < FRESH}
        if tag in self._loaded:
            return self._loaded[tag][1]
        profile = await self._fetch(user_id, tag)
        # The pictures aren't needed yet, but this way they're here by the time the stats are.
        fights, (seasons, gains), game, _ = await asyncio.gather(
            self._fights(tag), self._progress(tag, profile.get("trophies") or 0), self.brawlers(),
            self._pictures(read_stats(tag, profile, ())) if pictures else asyncio.sleep(0))
        stats = read_stats(tag, profile, game)
        place = placements(self.bot.get_cog("ClubOverview").snapshots()).get(tag)
        in_it = place and place.club == str((profile.get("club") or {}).get("tag") or "").lstrip("#")
        loaded = Loaded(stats=stats, gains=gains, fights=fights, seasons=seasons,
                        place=ROLE_LABELS.get(place.position, "") if in_it else "")
        self._loaded[tag] = (time.monotonic(), loaded)
        return loaded

    async def brawlers(self) -> list[dict]:
        at, game = self._game
        if not game or time.monotonic() - at > 12 * 3600:
            try:
                game = await self.api.brawlers()
                self._game = (time.monotonic(), game)
            except ApiError as e:  # an old list is better than none
                log.warning("Profile: %s", e)
        return game

    async def _fights(self, tag: str) -> list[Fight] | None:
        try:
            return read_battles(tag, await self.api.battlelog(tag))
        except ApiError as e:
            log.warning("Profile: %s", e)
            return None

    async def _past_seasons(self, tag: str) -> list[dict]:
        at, seasons = self._seasons.get(tag, (0, None))
        if seasons is not None and time.monotonic() - at < SEASONS_FRESH:
            return seasons
        try:
            seasons = [s for s in await self.api.seasons(tag) if s.get("trophyEnd") is not None and s.get("timestamp")]
        except ApiError as e:
            log.info("Profile: %s", e)
            return []
        now = time.monotonic()
        self._seasons = {k: v for k, v in self._seasons.items() if now - v[0] < SEASONS_FRESH} | {tag: (now, seasons)}
        return seasons

    async def _progress(self, tag: str, trophies: int) -> tuple[list[dict], Gains]:
        seasons, now = await self._past_seasons(tag), time.time()
        today, starts = report_day(now, config.tz), {}
        for period in ("day", "week"):
            since = period_start(today, period).isoformat()
            first = (await self.bot.db.first_member_trophies(since, [tag])).get(tag)
            if first and first[0] == since:  # a later record means they joined during the period
                starts[period] = first[2]
        season, last = season_gains(trophies, seasons, now)
        if len(starts) < 2 or season is None:
            try:
                push = await self.api.push(tag)
            except ApiError as e:
                log.info("Profile: %s", e)
                push = {}
            for period, key in (("day", "Daily"), ("week", "Weekly")):
                # If BrawlTools hadn't seen them since, their "start" is a moment ago and says nothing.
                if push.get(f"trophies{key}") and now - (push.get(f"timestamp{key}") or 0) > JUST_NOW:
                    starts.setdefault(period, push[f"trophies{key}"])
            if season is None and push.get("trophiesSeason"):
                season = trophies - push["trophiesSeason"]
        return seasons, Gains(today=trophies - starts["day"] if "day" in starts else None,
                              week=trophies - starts["week"] if "week" in starts else None,
                              season=season, last_season=last)

    async def _pictures(self, stats: Stats) -> dict[str, bytes | None]:
        want = {str(b.id): f"brawlers/borderless/{b.id}.png" for b in stats.brawlers[:5]}
        if stats.icon:
            want["icon"] = f"player-icons/{stats.icon}.png"
        if stats.badge:
            want["badge"] = f"club-badges/{stats.badge}.png"
        missing = [p for p in want.values() if p not in self._art]
        for path, data in zip(missing, await asyncio.gather(*(self.api.image(p) for p in missing))):
            if data:
                self._art[path] = data
        found = {key: self._art.get(path) for key, path in want.items()}
        while len(self._art) > 200:
            self._art.pop(next(iter(self._art)))
        return found

    async def build(self, user_id: int, tag: str, page: str) -> tuple[ProfileView, list[discord.File]]:
        page = page if page in PAGES else "overview"
        loaded, files = await self.load(user_id, tag, pictures=page == "overview"), []
        if page == "overview":
            art = await self._pictures(loaded.stats)
            image = await asyncio.to_thread(render_profile_card, loaded.stats, loaded.gains, loaded.place, art)
            files = [discord.File(image, filename="profile.png")]
        elif page == "seasons" and (bars := season_bars(loaded)):
            image = await asyncio.to_thread(render_season_chart, loaded.stats.name, bars)
            files = [discord.File(image, filename="seasons.png")]
        return ProfileView(loaded, page, user_id, self._shared_with(tag)), files

    # -- answering ---------------------------------------------------------

    async def show(self, interaction: discord.Interaction, tag: str) -> None:
        await interaction.response.defer(thinking=True)
        try:
            view, files = await self.build(interaction.user.id, tag, "overview")
        except Refused as e:
            # The "thinking" message is public, so take it down and tell only them.
            await interaction.delete_original_response()
            await interaction.followup.send(str(e), ephemeral=True)
            return
        await interaction.followup.send(view=view, files=files, allowed_mentions=NONE)

    async def turn(self, interaction: discord.Interaction, owner: int, tag: str, page: str) -> None:
        own = interaction.user.id == owner
        if own:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            view, files = await self.build(interaction.user.id, tag, page)
        except Refused as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        if own:
            await interaction.edit_original_response(view=view, attachments=files, allowed_mentions=NONE)
        else:
            await interaction.followup.send(view=view, files=files, ephemeral=True, allowed_mentions=NONE)

    @app_commands.command(name="me", description="Your Brawl Stars stats")
    @app_commands.guild_only()
    async def me(self, interaction: discord.Interaction) -> None:
        accounts = self.accounts_of(interaction.user.id)
        if not accounts:
            await interaction.response.send_message(
                view=card("### Link your account first\nVerify your Brawl Stars account, then `/me` shows your stats.",
                          buttons=[PanelButton("verify")]), ephemeral=True)
            return
        await self.show(interaction, accounts[0].tag)

    @app_commands.command(name="stats", description="Someone else's Brawl Stars stats")
    @app_commands.describe(member="A member who linked their account", tag="Any player tag, like #ABC123XYZ")
    @app_commands.guild_only()
    async def stats(self, interaction: discord.Interaction, member: discord.Member | None = None,
                    tag: str | None = None) -> None:
        problem = None
        if tag is not None:
            target = parse_tag(tag)
            if target is None:
                problem = "That doesn't look like a player tag. It's under your name in the game, like `#ABC123XYZ`."
        elif member is not None:
            accounts = self.accounts_of(member.id)
            target = accounts[0].tag if accounts else None
            problem = None if accounts else f"{member.mention} hasn't linked an account."
        else:
            problem = "Pick a member or enter a tag. For your own stats, use `/me`."
        if problem:
            await interaction.response.send_message(problem, ephemeral=True, allowed_mentions=NONE)
            return
        await self.show(interaction, target)

    @app_commands.command(name="compare", description="Two players' Brawl Stars stats side by side")
    @app_commands.describe(member="Who to compare with you", other="A second member, to compare those two instead",
                           tag="Or a player tag, like #ABC123XYZ")
    @app_commands.guild_only()
    async def compare(self, interaction: discord.Interaction, member: discord.Member | None = None,
                      other: discord.Member | None = None, tag: str | None = None) -> None:
        people = [p for p in (member, other) if p]
        if len(people) + (tag is not None) < 2:
            people.insert(0, interaction.user)
        sides: list[str] = []
        problem = None
        for person in people:
            if accounts := self.accounts_of(person.id):
                sides.append(accounts[0].tag)
            elif person.id == interaction.user.id:
                problem = problem or "Link your account with `/verify` first."
            else:
                problem = problem or f"{person.mention} hasn't linked an account."
        if tag is not None:
            sides.append(parse_tag(tag) or "")
            problem = problem or (None if sides[-1] else "That doesn't look like a player tag.")
        if not problem and (len(sides) != 2 or sides[0] == sides[1]):
            problem = "Pick two different players. With one member or one tag, you're the other one."
        if problem:
            await interaction.response.send_message(problem, ephemeral=True, allowed_mentions=NONE)
            return
        await interaction.response.defer(thinking=True)
        try:
            a, b = [await self.quick(interaction.user.id, t) for t in sides]
        except Refused as e:
            await interaction.delete_original_response()
            await interaction.followup.send(str(e), ephemeral=True)
            return
        # Only their icons are on this image.
        art = tuple(await asyncio.gather(*(self._pictures(replace(s, brawlers=(), badge=None)) for s in (a, b))))
        image = await asyncio.to_thread(render_compare_card, a, b, art)
        view = discord.ui.LayoutView(timeout=None)
        box = discord.ui.Container(accent_color=ACCENT)
        box.add_item(discord.ui.TextDisplay(f"### {player_link(a.name, a.tag)} vs {player_link(b.name, b.tag)}"))
        box.add_item(ProfileView._image("compare.png", f"{a.name} {a.trophies:,}, {b.name} {b.trophies:,} trophies"))
        box.add_item(discord.ui.TextDisplay("-# Stats from BrawlTools"))
        view.add_item(box)
        await interaction.followup.send(view=view, files=[discord.File(image, filename="compare.png")], allowed_mentions=NONE)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Profile(bot))
