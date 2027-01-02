"""/build, /events and /play: what's good right now (replaces BrawlTools' best build and events)."""
from __future__ import annotations

import io
import logging
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from ..brawltools import ApiError
from ..meta import CLOSE, GameMap, Pick, Suggestion, read_maps, suggest
from ..profile import Stats
from .club_overview import player_link
from .verification import ACCENT, API_DOWN, GAP, NONE, PanelButton, Refused, card

log = logging.getLogger(__name__)

EVENTS_FRESH = 300
BUILD_FRESH = 12 * 3600
BUILDS_KEPT = 30  # about 150 KB each
GOALS = {"wins": "Best win rates", "prestige": "Close to prestige"}


def _rates(picks: tuple[Pick, ...], limit: int) -> str:
    return ", ".join(f"{p.name} {p.rate:.0f}%" for p in picks[:limit])


def find_brawlers(game: list[dict], text: str) -> list[dict]:
    """Brawlers whose name contains the text, the closest match first. Spaces
    and signs don't matter, so "8bit" and "mr p" work too."""
    def plain(name: str) -> str:
        return "".join(c for c in name.lower() if c.isalnum())

    want = plain(text)
    found = [b for b in game if want in plain(b["name"]) and not b.get("locked")]
    return sorted(found, key=lambda b: (plain(b["name"]) != want, not plain(b["name"]).startswith(want), b["name"]))


class EventsButton(discord.ui.DynamicItem[discord.ui.Button], template=r"tpcd:ev:(?P<owner>[0-9]+):(?P<when>now|next)"):
    def __init__(self, owner: int, when: str, *, active: bool = False) -> None:
        super().__init__(discord.ui.Button(
            label="Playing now" if when == "now" else "Coming next", disabled=active,
            style=discord.ButtonStyle.primary if active else discord.ButtonStyle.secondary,
            custom_id=f"tpcd:ev:{owner}:{when}"))
        self.owner, self.when = owner, when

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]) -> "EventsButton":
        return cls(int(match["owner"]), match["when"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if cog := interaction.client.get_cog("Meta"):
            await cog.turn(interaction, self.owner, self.when, None)


class EventsMenu(discord.ui.DynamicItem[discord.ui.Select], template=r"tpcd:evm:(?P<owner>[0-9]+):(?P<when>now|next)"):
    """Opens one map."""

    def __init__(self, owner: int, when: str, maps: list[GameMap] = (), slot: int | None = None) -> None:
        super().__init__(discord.ui.Select(
            custom_id=f"tpcd:evm:{owner}:{when}", placeholder="Open a map",
            options=[discord.SelectOption(label=m.mode[:100], value=str(m.slot), description=m.name[:100],
                                          default=m.slot == slot) for m in maps[:25]] or [discord.SelectOption(label="-")]))
        self.owner, self.when = owner, when

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]) -> "EventsMenu":
        return cls(int(match["owner"]), match["when"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if cog := interaction.client.get_cog("Meta"):
            await cog.turn(interaction, self.owner, self.when, interaction.data["values"][0])


class EventsView(discord.ui.LayoutView):
    def __init__(self, maps: list[GameMap], owner: int, when: str, slot: str | None) -> None:
        super().__init__(timeout=None)
        box = discord.ui.Container(accent_color=ACCENT)
        one = next((m for m in maps if str(m.slot) == slot), None)
        clock = (lambda m: f"ends <t:{m.ends}:R>") if when == "now" else (lambda m: f"starts <t:{m.starts}:R>")
        if one:
            head = f"### {one.mode}\n**{discord.utils.escape_markdown(one.name)}**\n-# {clock(one)[0].upper()}{clock(one)[1:]}"
            box.add_item(discord.ui.Section(head, accessory=discord.ui.Thumbnail(one.icon)) if one.icon
                         else discord.ui.TextDisplay(head))
            lines = []
            for title, picks in (("High trophies", one.high), ("Low trophies", one.low)):
                if picks:
                    lines.append(f"**{title}**\n" + "\n".join(
                        f"{i}. {p.name}{GAP}**{p.rate:.1f}%** wins" for i, p in enumerate(picks[:5], 1)))
            box.add_item(discord.ui.TextDisplay("\n\n".join(lines) or "No win rates for this map yet."))
            if one.image:
                box.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(one.image, description=f"Map: {one.name}"[:256])))
        else:
            rows = [f"**{m.mode}**{GAP}{discord.utils.escape_markdown(m.name)}\n-# {clock(m)}"
                    + (f"{GAP}{_rates(m.high or m.low, 3)}" if m.high or m.low else "") for m in maps]
            box.add_item(discord.ui.TextDisplay(f"### {'Playing now' if when == 'now' else 'Coming next'}\n"
                                                "-# The best brawlers on each map, by win rate at high trophies"))
            box.add_item(discord.ui.Separator())
            box.add_item(discord.ui.TextDisplay("\n".join(rows)[:3500] or "Nothing to show right now."))
        box.add_item(discord.ui.TextDisplay("-# Stats from BrawlTools"))
        self.add_item(box)
        if maps:
            self.add_item(discord.ui.ActionRow(EventsMenu(owner, when, maps, one.slot if one else None)))
        # A list view's own button is off, a map's button leads back to the list.
        self.add_item(discord.ui.ActionRow(
            *(EventsButton(owner, w, active=w == when and one is None) for w in ("now", "next"))))


def play_text(stats: Stats, picks: list[Suggestion], goal: str) -> str:
    lines = [f"### What to play right now\n-# For {player_link(stats.name, stats.tag)}{GAP}{GOALS[goal].lower()}"]
    for s in picks:
        b = s.brawler
        near = f"{GAP}**{b.to_prestige}** to prestige {b.prestige + 1}" if 0 < b.to_prestige <= CLOSE else ""
        lines.append(f"**{b.name}** in {s.map.mode}\n-# {discord.utils.escape_markdown(s.map.name)}{GAP}"
                     f"{s.rate:.0f}% wins{GAP}{b.trophies:,} trophies{near}{GAP}ends <t:{s.map.ends}:R>")
    if not picks:
        lines.append("None of your brawlers that are close to a prestige are among the best on today's maps."
                     if goal == "prestige" else "None of your Power 9+ brawlers are among the best on today's maps.")
    lines.append("-# Win rates of all players on these maps, from BrawlTools")
    return "\n".join(lines)


class Meta(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._events: tuple[float, dict] = (0, {})
        self._builds: dict[int, tuple[float, bytes]] = {}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(EventsButton, EventsMenu)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(EventsButton, EventsMenu)

    @property
    def profiles(self):
        return self.bot.get_cog("Profile")

    async def maps(self, when: str) -> list[GameMap]:
        at, data = self._events
        if not data or time.monotonic() - at > EVENTS_FRESH:
            try:
                data = await self.profiles.api.events()
                self._events = (time.monotonic(), data)
            except ApiError as e:
                log.warning("Events: %s", e)
                if not data:
                    raise Refused(API_DOWN) from e
        return read_maps(data.get("activeEvents" if when == "now" else "upcomingEvents"), time.time())

    async def turn(self, interaction: discord.Interaction, owner: int, when: str, slot: str | None) -> None:
        own = interaction.user.id == owner
        if own:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            view = EventsView(await self.maps(when), interaction.user.id, when, slot)
        except Refused as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        if own:
            await interaction.edit_original_response(view=view, allowed_mentions=NONE)
        else:
            await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=NONE)

    @app_commands.command(name="events", description="Brawl Stars maps now and next, with the best brawlers on each")
    @app_commands.guild_only()
    async def events(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        try:
            view = EventsView(await self.maps("now"), interaction.user.id, "now", None)
        except Refused as e:
            await self._refuse(interaction, e)
            return
        await interaction.followup.send(view=view, allowed_mentions=NONE)

    @staticmethod
    async def _refuse(interaction: discord.Interaction, e: Refused) -> None:
        # The "thinking" message is public, so take it down and tell only them.
        await interaction.delete_original_response()
        await interaction.followup.send(str(e), ephemeral=True)

    @app_commands.command(name="play", description="Which of your brawlers to play on today's maps")
    @app_commands.describe(goal="What you're after (default: best win rates)")
    @app_commands.choices(goal=[app_commands.Choice(name=label, value=key) for key, label in GOALS.items()])
    @app_commands.guild_only()
    async def play(self, interaction: discord.Interaction, goal: str = "wins") -> None:
        accounts = self.profiles.accounts_of(interaction.user.id)
        if not accounts:
            await interaction.response.send_message(
                view=card("### Link your account first\nVerify your Brawl Stars account, then `/play` can pick from your brawlers.",
                          buttons=[PanelButton("verify")]), ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        try:
            stats = await self.profiles.quick(interaction.user.id, accounts[0].tag)
            text = play_text(stats, suggest(stats, await self.maps("now"), goal), goal)
        except Refused as e:
            await self._refuse(interaction, e)
            return
        await interaction.followup.send(view=card(text), allowed_mentions=NONE)

    # -- builds ------------------------------------------------------------

    async def _brawler_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        try:
            game = await self.profiles.brawlers()
        except Refused:
            return []
        return [app_commands.Choice(name=b["name"], value=b["name"]) for b in find_brawlers(game, current)[:25]]

    @app_commands.command(name="build", description="The best build for a brawler")
    @app_commands.describe(brawler="Start typing a name and pick it from the list")
    @app_commands.autocomplete(brawler=_brawler_choices)
    @app_commands.guild_only()
    async def build(self, interaction: discord.Interaction, brawler: str) -> None:
        await interaction.response.defer(thinking=True)
        try:
            found = find_brawlers(await self.profiles.brawlers(), brawler)
            if not found:
                raise Refused("I don't know that brawler. Start typing and pick one from the list.")
            name = found[0]["name"]
            image = await self._build_image(interaction.user.id, found[0]["id"])
        except Refused as e:
            await self._refuse(interaction, e)
            return
        view = discord.ui.LayoutView(timeout=None)
        box = discord.ui.Container(accent_color=ACCENT)
        box.add_item(discord.ui.TextDisplay(f"### Best build for {name}"))
        box.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem("attachment://build.jpg", description=f"Best build for {name}")))
        box.add_item(discord.ui.TextDisplay("-# Works on most maps, so change it to fit yours. From BrawlTools"))
        view.add_item(box)
        await interaction.followup.send(view=view, file=discord.File(io.BytesIO(image), filename="build.jpg"))

    async def _build_image(self, user_id: int, brawler: int) -> bytes:
        at, image = self._builds.get(brawler, (0, b""))
        if image and time.monotonic() - at < BUILD_FRESH:
            return image
        self.profiles.allow(user_id)
        try:
            image = await self.profiles.api.best_build(brawler)
        except ApiError as e:
            if e.status == 404:
                raise Refused("There's no build for that brawler yet.") from e
            log.warning("Build: %s", e)
            raise Refused("Builds aren't available right now. Try again later.") from e
        self._builds.pop(brawler, None)
        self._builds[brawler] = (time.monotonic(), image)
        while len(self._builds) > BUILDS_KEPT:
            self._builds.pop(next(iter(self._builds)))
        return image


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Meta(bot))
