"""Chat XP, /rank and /leaderboard (replaces AmariBot).

Works like Amari so nothing changes for members: 1 XP per message with an
8 second cooldown, the same level curve and the same stacking level roles.
/xp import copies everyone's XP from Amari's public leaderboard, so the
switch keeps every level. Run it again right before Amari is removed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from ..checks import staff_only
from ..levels import (
    COOLDOWN,
    LEVELS_CHANNEL,
    REWARD_MESSAGES,
    REWARD_ROLES,
    TPCD_GUILD_ID,
    XP_PER_MESSAGE,
    level_for_xp,
    next_reward,
    parse_amari,
    ranked,
    reward_roles,
    top_reward,
    xp_for_level,
)
from ..rank_card import GOLD, RankCard, render_rank_card

log = logging.getLogger(__name__)

PAGE_SIZE = 10
ACCENT = 0xF2B84B
MEDALS = ("🥇", "🥈", "🥉")
GAP = "\u2003"  # em space
ANNOUNCE_KEY = "level_announcements"  # {"where": "off" | "here" | "channel", "channel": id}
ANNOUNCE_WHERE = {"off": "Off", "here": "Where they chat", "channel": "One channel"}
XP_TYPES = (discord.MessageType.default, discord.MessageType.reply)
AMARI_API = "https://amaribot.com/api/leaderboard"
AMARI_MAX_PAGES = 100
ROLE_RETRY = 3600  # after a failed role update, wait this long before trying again


def _rgb(colour: discord.Colour | None) -> tuple[int, int, int] | None:
    return colour.to_rgb() if colour and colour.value else None


def _page_count(total: int) -> int:
    return max(1, math.ceil(total / PAGE_SIZE))


class PageButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tpcd:lb:(?P<owner>[0-9]+):(?P<page>[0-9]+|me)(?::[a-z])?",
):
    """Leaderboard paging. The owner flips their own message; anyone else
    who clicks gets a private copy of that page."""

    def __init__(self, owner: int, page: int | str, *, slot: str = "", label: str | None = None,
                 emoji: str | None = None, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label=label, emoji=emoji, disabled=disabled, style=discord.ButtonStyle.secondary,
                custom_id=f"tpcd:lb:{owner}:{page}" + (f":{slot}" if slot else ""),
            )
        )
        self.owner, self.page = owner, page

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: re.Match[str]) -> "PageButton":
        page = match["page"]
        return cls(int(match["owner"]), page if page == "me" else int(page))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog: Levels | None = interaction.client.get_cog("Levels")  # type: ignore[assignment]
        if cog is not None:
            await cog.flip(interaction, self.owner, self.page)


class LeaderboardView(discord.ui.LayoutView):
    def __init__(self, guild: discord.Guild, board: list, viewer: discord.abc.User, page: int) -> None:
        super().__init__(timeout=None)
        pages = _page_count(len(board))
        page = min(max(page, 0), pages - 1)
        mine = next((i for i, r in enumerate(board) if r["user_id"] == viewer.id), None)

        head = f"### Leaderboard\n-# {discord.utils.escape_markdown(guild.name)}{GAP}{len(board):,} members ranked"
        icon = guild.icon.url if guild.icon else None
        box = discord.ui.Container(accent_color=ACCENT)
        box.add_item(discord.ui.Section(head, accessory=discord.ui.Thumbnail(icon)) if icon
                     else discord.ui.TextDisplay(head))
        box.add_item(discord.ui.Separator())

        rows = []
        for place, r in enumerate(board[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page * PAGE_SIZE + 1):
            level = level_for_xp(r["xp"])
            mark = MEDALS[place - 1] if place <= len(MEDALS) else f"**#{place}**"
            you = "  (you)" if r["user_id"] == viewer.id else ""
            rows.append(f"{mark} <@{r['user_id']}>{you}\n"
                        f"-# Level **{level}**{GAP}{r['xp']:,} / {xp_for_level(level + 1):,} XP")
        box.add_item(discord.ui.TextDisplay("\n".join(rows) or "Nobody has earned XP yet."))
        box.add_item(discord.ui.Separator())

        if mine is None:
            footer = "-# You haven't earned any XP yet. Chat to get on the board."
        else:
            xp = board[mine]["xp"]
            footer = f"-# You're **#{mine + 1}** at level **{level_for_xp(xp)}** with **{xp:,}** XP"
        box.add_item(discord.ui.TextDisplay(footer))

        owner = viewer.id
        buttons = [
            PageButton(owner, max(page - 1, 0), slot="p", emoji="◀️", disabled=page == 0),
            discord.ui.Button(label=f"{page + 1} / {pages}", disabled=True, custom_id="tpcd:lb:at"),
            PageButton(owner, min(page + 1, pages - 1), slot="n", emoji="▶️", disabled=page >= pages - 1),
        ]
        if mine is not None:
            buttons.append(PageButton(owner, "me", label="Find me", disabled=mine // PAGE_SIZE == page))
        box.add_item(discord.ui.ActionRow(*buttons))
        self.add_item(box)


class LevelUpView(discord.ui.LayoutView):
    """Amari's level-up message: who levelled up, their avatar and a ping.
    Reward levels use TPCD's own texts; the rest say what the next reward is."""

    def __init__(self, member: discord.Member, level: int, xp: int) -> None:
        super().__init__(timeout=None)
        role_id = REWARD_ROLES.get(level)
        role = member.guild.get_role(role_id) if role_id else None
        name = discord.utils.escape_markdown(member.display_name)
        lines = [f"### {name} leveled up!"]
        if role_id:
            lines.append(REWARD_MESSAGES[level].format(user=member.mention, reward=f"<@&{role_id}>"))
            lines.append(f"-# Track your progress with /rank in <#{LEVELS_CHANNEL}>")
        else:
            lines.append(f"🎉 **Level Up!**\nCongrats {member.mention}, you have now reached **Level {level}**!")
            if upcoming := next_reward(level):
                need, rid = upcoming
                lines.append(f"-# Next reward: <@&{rid}> at level {need}, {xp_for_level(need) - xp:,} XP to go")
        accent = role.colour.value if role and role.colour.value else ACCENT
        box = discord.ui.Container(accent_color=accent)
        box.add_item(discord.ui.Section("\n".join(lines),
                                        accessory=discord.ui.Thumbnail(member.display_avatar.url)))
        self.add_item(box)


class Levels(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._last: dict[int, float] = {}  # user -> when they last earned XP
        self._roles_paused_until = 0.0
        self.announce: dict = {"where": "off"}

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(PageButton)
        raw = await self.bot.db.kv_get(ANNOUNCE_KEY)
        if raw:
            self.announce = json.loads(raw)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(PageButton)

    # -- earning XP --------------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.guild.id != TPCD_GUILD_ID:
            return
        if message.author.bot or message.webhook_id or message.type not in XP_TYPES:
            return
        now = time.monotonic()
        uid = message.author.id
        if now - self._last.get(uid, -COOLDOWN) < COOLDOWN:
            return
        self._last[uid] = now
        if len(self._last) > 5000:  # forget people whose cooldown is long over
            self._last = {k: v for k, v in self._last.items() if now - v < COOLDOWN}
        total = await self.bot.db.add_xp(uid, XP_PER_MESSAGE, message.author.name, time.time())
        before, after = level_for_xp(total - XP_PER_MESSAGE), level_for_xp(total)
        if after > before and isinstance(message.author, discord.Member):
            await self.give_rewards(message.author, after)
            await self.announce_level(message, after, total)

    async def announce_level(self, message: discord.Message, level: int, xp: int) -> None:
        where = self.announce.get("where", "off")
        if where == "off":
            return
        channel = message.channel if where == "here" else message.guild.get_channel(self.announce.get("channel", 0))
        if channel is None:
            return
        try:
            await channel.send(view=LevelUpView(message.author, level, xp),
                               allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                                                                 users=[message.author]))
        except discord.HTTPException as e:
            log.warning("Couldn't post %s's level-up in #%s: %s", message.author, channel, e)

    async def give_rewards(self, member: discord.Member, level: int) -> None:
        """Hand out every reward role up to this level that the member is missing."""
        if time.monotonic() < self._roles_paused_until:
            return
        missing = [
            role for rid in reward_roles(level)
            if member.get_role(rid) is None and (role := member.guild.get_role(rid)) is not None
        ]
        if not missing:
            return
        try:
            await member.add_roles(*missing, reason=f"Reached level {level}")
        except discord.HTTPException as e:
            log.warning("Couldn't give level roles to %s: %s", member, e)
            self._roles_paused_until = time.monotonic() + ROLE_RETRY

    # -- shared --------------------------------------------------------------

    async def board(self, guild: discord.Guild, key: str = "xp") -> list:
        present = {m.id for m in guild.members if not m.bot}
        return ranked(await self.bot.db.all_xp(), present, key)

    def leaderboard_view(self, guild: discord.Guild, board: list, viewer: discord.abc.User,
                         page: int | str) -> LeaderboardView:
        if page == "me":
            page = next((i for i, r in enumerate(board) if r["user_id"] == viewer.id), 0) // PAGE_SIZE
        return LeaderboardView(guild, board, viewer, int(page))

    async def flip(self, interaction: discord.Interaction, owner: int, page: int | str) -> None:
        board = await self.board(interaction.guild)
        view = self.leaderboard_view(interaction.guild, board, interaction.user, page)
        none = discord.AllowedMentions.none()
        if interaction.user.id == owner:
            await interaction.response.edit_message(view=view, allowed_mentions=none)
        else:
            await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=none)

    async def rank_card(self, member: discord.Member) -> RankCard:
        row = await self.bot.db.get_xp(member.id)
        xp, weekly = (row["xp"], row["weekly_xp"]) if row else (0, 0)
        level = level_for_xp(xp)
        server = await self.board(member.guild)
        week = ranked(server, {r["user_id"] for r in server}, "weekly_xp")

        def place(rows: list) -> int | None:
            return next((i + 1 for i, r in enumerate(rows) if r["user_id"] == member.id), None)

        role = member.guild.get_role(rid) if (rid := top_reward(level)) else None
        first = _rgb(role.colour) if role else None
        second = (_rgb(role.secondary_colour) if role else None) or first
        try:
            avatar = await member.display_avatar.replace(size=256, format="png").read()
        except discord.HTTPException:
            avatar = None
        return RankCard(
            name=member.display_name, avatar=avatar, level=level, xp=xp,
            level_start=xp_for_level(level), level_end=xp_for_level(level + 1),
            server_rank=place(server), weekly_rank=place(week), weekly_xp=weekly,
            role_name=role.name if role else None, colors=(first or GOLD, second or GOLD),
        )

    # -- commands ------------------------------------------------------------

    @app_commands.command(name="rank", description="Show your level card, or someone else's")
    @app_commands.describe(member="Whose card to show (leave empty for yours)")
    @app_commands.guild_only()
    async def rank(self, interaction: discord.Interaction, member: discord.Member | None = None) -> None:
        member = member or interaction.user
        if member.bot:
            await interaction.response.send_message("Bots don't earn XP.", ephemeral=True)
            return
        await interaction.response.defer()
        card = await self.rank_card(member)
        image = await asyncio.to_thread(render_rank_card, card)
        await interaction.followup.send(file=discord.File(image, filename="rank.png"))

    leaderboard = app_commands.Group(name="leaderboard", description="Server XP rankings", guild_only=True)

    @leaderboard.command(name="normal", description="Everyone ranked by total XP")
    @app_commands.describe(page="Page to open (10 members per page)")
    async def leaderboard_normal(self, interaction: discord.Interaction,
                                 page: app_commands.Range[int, 1, 1000] | None = None) -> None:
        board = await self.board(interaction.guild)
        view = self.leaderboard_view(interaction.guild, board, interaction.user, (page or 1) - 1)
        await interaction.response.send_message(view=view, allowed_mentions=discord.AllowedMentions.none())

    xp = app_commands.Group(name="xp", description="Manage chat XP", guild_only=True)

    @xp.command(name="import", description="Copy everyone's XP from AmariBot's leaderboard")
    @staff_only()
    async def xp_import(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            entries = await fetch_amari(interaction.guild_id)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.warning("Amari import failed: %r", e)
            await interaction.followup.send(
                "Couldn't read AmariBot's leaderboard right now, so nothing was changed. Try again in a bit.",
                ephemeral=True,
            )
            return
        result = parse_amari(entries)
        if not result.rows:
            await interaction.followup.send(
                "AmariBot's leaderboard came back empty, so nothing was changed.", ephemeral=True
            )
            return
        await self.bot.db.import_xp(result.rows, time.time())
        present = {m.id for m in interaction.guild.members}
        gone = sum(row[0] not in present for row in result.rows)
        lines = [f"Copied XP for **{len(result.rows):,}** members from AmariBot."]
        if gone:
            lines.append(f"{gone:,} of them have left the server. Their XP is kept in case they come back, "
                         "but they don't show on the leaderboard.")
        if result.skipped:
            lines.append(f"{result.skipped:,} rows couldn't be read and were skipped.")
        if result.level_mismatches:
            lines.append(f"{result.level_mismatches:,} levels didn't match Amari's. Worth a look.")
        lines.append("-# Run this again right before removing Amari to bring over the latest XP.")
        log.info("Imported XP for %d members from Amari", len(result.rows))
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @xp.command(name="levelups", description="Turn level-up messages on or off, or pick where they go")
    @app_commands.describe(where="Where level-up messages are posted",
                           channel="The channel to use when 'where' is One channel")
    @app_commands.choices(where=[app_commands.Choice(name=n, value=v) for v, n in ANNOUNCE_WHERE.items()])
    @staff_only()
    async def xp_levelups(self, interaction: discord.Interaction, where: app_commands.Choice[str],
                          channel: discord.TextChannel | None = None) -> None:
        if where.value == "channel":
            if channel is None:
                await interaction.response.send_message("Pick the channel too.", ephemeral=True)
                return
            if not channel.permissions_for(interaction.guild.me).send_messages:
                await interaction.response.send_message(f"I can't post in {channel.mention}.", ephemeral=True)
                return
        self.announce = {"where": where.value, "channel": channel.id if channel else 0}
        await self.bot.db.kv_set(ANNOUNCE_KEY, json.dumps(self.announce))
        text = {
            "off": "Level-up messages are off.",
            "here": "Level-ups now get posted in the channel where the member levels up.",
            "channel": f"Level-ups now get posted in {channel.mention if channel else ''}.",
        }[where.value]
        amari = any(m.bot and "amari" in m.name.lower() for m in interaction.guild.members)
        if where.value != "off" and amari:
            text += "\n-# AmariBot is still in the server, so its level-ups will post too until it's removed."
        await interaction.response.send_message(text, ephemeral=True)

    @xp.command(name="preview", description="See what the level-up message looks like at a level")
    @app_commands.describe(level="The level to preview")
    @staff_only()
    async def xp_preview(self, interaction: discord.Interaction,
                         level: app_commands.Range[int, 1, 200]) -> None:
        view = LevelUpView(interaction.user, level, xp_for_level(level))
        await interaction.response.send_message(view=view, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


async def fetch_amari(guild_id: int) -> list[dict]:
    """Every row of Amari's public leaderboard for this server."""
    headers = {"x-user-agent": "Amari-bot-v1", "User-Agent": "TPCD Bot"}
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
        async def get_page(page: int) -> dict:
            async with session.get(AMARI_API, params={"guildId": str(guild_id), "page": str(page)}) as r:
                r.raise_for_status()
                return await r.json(content_type=None)

        return await collect_amari(get_page)


async def collect_amari(get_page, attempts: int = 3, pause: float = 0.5) -> list[dict]:
    """Page through the leaderboard (50 a page). When someone's rank changes
    mid-way the pages shift, so a row can repeat and another go missing. If
    a pass doesn't see everyone, go again; later rows win in parse_amari."""
    seen: list[dict] = []
    for attempt in range(attempts):
        rows: list[dict] = []
        total = 0
        for page in range(1, AMARI_MAX_PAGES + 1):
            data = await get_page(page)
            batch = data.get("data") if isinstance(data, dict) else None
            if not isinstance(batch, list):
                raise ValueError("unexpected response from Amari")
            rows += batch
            total = int(data.get("total_count") or 0)
            if not batch or len(rows) >= total:
                break
            await asyncio.sleep(pause)
        seen += rows
        if len({str(r.get("id")) for r in rows if isinstance(r, dict)}) >= total:
            return rows
        log.info("Amari pages shifted during import (pass %d), going again", attempt + 1)
        await asyncio.sleep(pause * 4)
    return seen


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Levels(bot))
