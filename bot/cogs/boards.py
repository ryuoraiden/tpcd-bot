"""/leaderboard trophies, ranked and push: the seven clubs in one ranking.

Everything comes from data the club overview already keeps, so a board costs
no API requests. Trophies are as fresh as the last club check, and the push
boards count from the same midnight records as /club progress. The commands
themselves sit in the levels cog, which owns the /leaderboard group.
"""
from __future__ import annotations

import re
import time

import discord
from discord.ext import commands

from ..boards import BOARDS, PUSHES, Entry, build_board
from ..clubs import day_start, period_start, ranked_tier, report_day
from ..config import config
from .club_overview import club_names, player_link
from .levels import ACCENT, GAP, MEDALS, PAGE_SIZE, _page_count

NONE = discord.AllowedMentions.none()
TITLES = {"trophies": "Most trophies", "ranked": "Highest ranked",
          "day": "Biggest push today", "week": "Biggest push this week", "month": "Biggest push this month"}


class BoardButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tpcd:bb:(?P<board>[a-z]+):(?P<owner>[0-9]+):(?P<page>[0-9]+|me)(?::[a-z])?",
):
    """Flips pages. The owner flips their own message, anyone else gets a copy."""

    def __init__(self, board: str, owner: int, page: int | str, *, slot: str = "", label: str | None = None,
                 emoji: str | None = None, disabled: bool = False) -> None:
        super().__init__(discord.ui.Button(
            label=label, emoji=emoji, disabled=disabled, style=discord.ButtonStyle.secondary,
            custom_id=f"tpcd:bb:{board}:{owner}:{page}" + (f":{slot}" if slot else "")))
        self.board, self.owner, self.page = board, owner, page

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: re.Match[str]) -> "BoardButton":
        page = match["page"]
        return cls(match["board"], int(match["owner"]), page if page == "me" else int(page))

    async def callback(self, interaction: discord.Interaction) -> None:
        if cog := interaction.client.get_cog("Boards"):
            await cog.turn(interaction, self.owner, self.board, self.page)


class BoardMenu(discord.ui.DynamicItem[discord.ui.Select], template=r"tpcd:bbm:(?P<owner>[0-9]+)"):
    """Switches to another board."""

    def __init__(self, owner: int, board: str = "") -> None:
        super().__init__(discord.ui.Select(
            custom_id=f"tpcd:bbm:{owner}", placeholder="Choose a leaderboard",
            options=[discord.SelectOption(label=label, value=key, description=about, default=key == board)
                     for key, (label, about) in BOARDS.items()]))
        self.owner = owner

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select,
                             match: re.Match[str]) -> "BoardMenu":
        return cls(int(match["owner"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        if cog := interaction.client.get_cog("Boards"):
            await cog.turn(interaction, self.owner, interaction.data["values"][0], 0)


class BoardView(discord.ui.LayoutView):
    def __init__(self, board: str, rows: list[Entry], viewer: int, page: int | str, *, mine: set[str],
                 clubs: dict[str, str], icons, icon_url: str | None, note: str) -> None:
        super().__init__(timeout=None)
        spot = next((i for i, e in enumerate(rows) if e.tag in mine), None)
        pages = _page_count(len(rows))
        page = (spot or 0) // PAGE_SIZE if page == "me" else min(max(int(page), 0), pages - 1)

        def value(e: Entry) -> str:
            if board == "trophies":
                return f"{icons['trophy']}\u00a0**{e.trophies:,}**"
            if board == "ranked":
                tier, division = ranked_tier(e.ranked) or ("?", "")
                return (f"{icons[tier]}\u00a0**{f'{tier.capitalize()} {division}'.strip()}**"
                        + (f"{GAP}{e.elo:,} elo" if e.elo else ""))
            return f"**+{e.gain:,}**{GAP}{icons['trophy']}\u00a0{e.trophies:,}"

        head = f"### {TITLES[board]}\n-# {note}"
        box = discord.ui.Container(accent_color=ACCENT)
        box.add_item(discord.ui.Section(head, accessory=discord.ui.Thumbnail(icon_url)) if icon_url
                     else discord.ui.TextDisplay(head))
        box.add_item(discord.ui.Separator())
        lines = []
        for place, e in enumerate(rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page * PAGE_SIZE + 1):
            mark = MEDALS[place - 1] if place <= len(MEDALS) else f"**#{place}**"
            lines.append(f"{mark} **{player_link(e.name, e.tag)}**{'  (you)' if e.tag in mine else ''}\n"
                         f"-# {value(e)}{GAP}{clubs.get(e.club, '')}{f'{GAP}🆕' if e.new and board in PUSHES else ''}")
        empty = "No ranked data yet, try again in a few minutes." if board == "ranked" else "Nobody has gained trophies yet."
        box.add_item(discord.ui.TextDisplay("\n".join(lines) or empty))
        box.add_item(discord.ui.Separator())

        if spot is not None:
            own = f"**+{rows[spot].gain:,}** trophies" if board in PUSHES else value(rows[spot])
            foot = f"You're **#{spot + 1}** of {len(rows)} with {own}"
        elif not mine:
            foot = "Link your account with `/verify` to see your own place."
        else:
            foot = {"trophies": "Only members of the seven TPCD clubs are on this board.",
                    "ranked": "You're not on this board. It's for TPCD club members who have a rank."}.get(
                board, "You're not on this board. It's for TPCD club members who gained trophies.")
        box.add_item(discord.ui.TextDisplay(f"-# {foot}"))

        buttons = [
            BoardButton(board, viewer, max(page - 1, 0), slot="p", emoji="◀️", disabled=page == 0),
            discord.ui.Button(label=f"{page + 1} / {pages}", disabled=True, custom_id="tpcd:bb:at"),
            BoardButton(board, viewer, min(page + 1, pages - 1), slot="n", emoji="▶️", disabled=page >= pages - 1),
        ]
        if spot is not None:
            buttons.append(BoardButton(board, viewer, "me", label="Find me", disabled=spot // PAGE_SIZE == page))
        box.add_item(discord.ui.ActionRow(*buttons))
        self.add_item(box)
        self.add_item(discord.ui.ActionRow(BoardMenu(viewer, board)))


class Boards(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(BoardButton, BoardMenu)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(BoardButton, BoardMenu)

    async def build(self, guild: discord.Guild, viewer: int, board: str, page: int | str) -> BoardView | None:
        """None while there's no club data at all."""
        overview = self.bot.get_cog("ClubOverview")
        snapshots = overview.snapshots() if overview else {}
        if not snapshots:
            return None
        board = board if board in BOARDS else "trophies"
        firsts, since = {}, ""
        if board in PUSHES:
            start = period_start(report_day(time.time(), config.tz), board)
            since = start.isoformat()
            tags = [m["tag"] for data, _ in snapshots.values() for m in data["members"]]
            firsts = await self.bot.db.first_member_trophies(since, tags)
            note = f"Since <t:{int(day_start(start, config.tz))}:f>"
        else:
            note = "Every member of the TPCD clubs"
        rows = build_board(board, snapshots, ranked=overview.ranked_map(), elo=overview.elo_map(),
                           firsts=firsts, since=since)
        if board == "ranked":
            note += f"{GAP}updated every few hours"
        else:
            note += f"{GAP}updated <t:{int(min(at for _, at in snapshots.values()))}:R>"
        if board in PUSHES and any(e.new for e in rows):
            note += f"{GAP}🆕 joined since"
        verification = self.bot.get_cog("Verification")
        return BoardView(
            board, rows, viewer, page, mine={a.tag for a in verification.of(viewer)} if verification else set(),
            clubs=club_names(self.bot), icons=overview.icons, icon_url=guild.icon.url if guild.icon else None, note=note)

    async def show(self, interaction: discord.Interaction, board: str, page: int) -> None:
        view = await self.build(interaction.guild, interaction.user.id, board, page)
        if view is None:
            await interaction.response.send_message("No club data yet, try again in a minute.", ephemeral=True)
            return
        await interaction.response.send_message(view=view, allowed_mentions=NONE)

    async def turn(self, interaction: discord.Interaction, owner: int, board: str, page: int | str) -> None:
        view = await self.build(interaction.guild, interaction.user.id, board, page)
        if view is None:
            await interaction.response.send_message("No club data yet, try again in a minute.", ephemeral=True)
        elif interaction.user.id == owner:
            await interaction.response.edit_message(view=view, allowed_mentions=NONE)
        else:
            await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=NONE)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Boards(bot))
