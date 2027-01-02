"""Chat XP, /rank and /leaderboard (replaces AmariBot).

Works like Amari so nothing changes for members: 1 XP per message with an
8 second cooldown, the same level curve and the same stacking level roles.
/xp import copies everyone's XP from Amari's public leaderboard, so the
switch keeps every level. Run it again right before Amari is removed.

Weeks run Monday 12 AM to Monday 12 AM: the top 5 get posted and the weekly
board starts again from 0 (with Amari, staff did that by hand).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from datetime import date, timedelta

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..accounts import without_club
from ..checks import staff_only
from ..clubs import PERIODS, day_start, period_start, report_day
from ..config import config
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
    podium,
    ranked,
    reward_roles,
    top_reward,
    xp_for_level,
)
from ..rank_card import GOLD, RankCard, render_rank_card
from ..winners_card import Winner, render_winners_card

log = logging.getLogger(__name__)

PAGE_SIZE = 10
ACCENT = 0xF2B84B
MEDALS = ("🥇", "🥈", "🥉")
GAP = "\u2003"  # em space
ANNOUNCE_KEY = "level_announcements"  # {"where": "off" | "here" | "channel", "channel": id}
# {"start": Monday of the running week, "first": still the count carried over from Amari,
#  "closed": a finished week whose winners aren't posted yet, "on": bool, "channel": id}
WEEK_KEY = "weekly_xp"
WINNER_PLACES = 5  # 8 to 15 members earn XP in a normal week, so a top 10 would be nearly everyone
WINNERS_SHOWN = 8  # only matters when a lot of people tie
ANNOUNCE_WHERE = {"off": "Off", "here": "Where they chat", "channel": "One channel"}
XP_TYPES = (discord.MessageType.default, discord.MessageType.reply)
AMARI_API = "https://amaribot.com/api/leaderboard"
AMARI_MAX_PAGES = 100
ROLE_RETRY = 3600  # after a failed role update, wait this long before trying again


def _rgb(colour: discord.Colour | None) -> tuple[int, int, int] | None:
    return colour.to_rgb() if colour and colour.value else None


def _this_monday() -> date:
    return period_start(report_day(time.time(), config.tz), "week")


def _next_reset() -> int:
    return int(day_start(_this_monday() + timedelta(days=7), config.tz))


def earns_xp(channel) -> bool:
    """Only channels everyone can see. Staff channels and tickets would give a
    few members XP nobody else can get (Amari couldn't see those either)."""
    if isinstance(channel, discord.Thread):
        if channel.is_private() or channel.parent is None:
            return False
        channel = channel.parent
    return channel.permissions_for(channel.guild.default_role).view_channel


def _page_count(total: int) -> int:
    return max(1, math.ceil(total / PAGE_SIZE))


class PageButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tpcd:lb(?P<weekly>w?):(?P<owner>[0-9]+):(?P<page>[0-9]+|me)(?::[a-z])?",
):
    """Leaderboard paging. The owner flips their own message; anyone else
    who clicks gets a private copy of that page."""

    def __init__(self, owner: int, page: int | str, *, weekly: bool = False, slot: str = "",
                 label: str | None = None, emoji: str | None = None, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label=label, emoji=emoji, disabled=disabled, style=discord.ButtonStyle.secondary,
                custom_id=f"tpcd:lb{'w' if weekly else ''}:{owner}:{page}" + (f":{slot}" if slot else ""),
            )
        )
        self.owner, self.page, self.weekly = owner, page, weekly

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: re.Match[str]) -> "PageButton":
        page = match["page"]
        return cls(int(match["owner"]), page if page == "me" else int(page), weekly=bool(match["weekly"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        cog: Levels | None = interaction.client.get_cog("Levels")  # type: ignore[assignment]
        if cog is not None:
            await cog.flip(interaction, self.owner, self.page, weekly=self.weekly)


class LeaderboardView(discord.ui.LayoutView):
    def __init__(self, guild: discord.Guild, board: list, viewer: discord.abc.User, page: int, *,
                 weekly: bool = False) -> None:
        super().__init__(timeout=None)
        pages = _page_count(len(board))
        page = min(max(page, 0), pages - 1)
        mine = next((i for i, r in enumerate(board) if r["user_id"] == viewer.id), None)

        head = (f"### {'Weekly leaderboard' if weekly else 'Leaderboard'}\n"
                f"-# {discord.utils.escape_markdown(guild.name)}{GAP}{len(board):,} members ranked"
                + (f"{GAP}resets <t:{_next_reset()}:R>" if weekly else ""))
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
            stats = (f"**{r['weekly_xp']:,}** XP this week{GAP}Level **{level}**" if weekly else
                     f"Level **{level}**{GAP}{r['xp']:,} / {xp_for_level(level + 1):,} XP")
            rows.append(f"{mark} <@{r['user_id']}>{you}\n-# {stats}")
        box.add_item(discord.ui.TextDisplay(
            "\n".join(rows) or f"Nobody has earned XP{' this week' if weekly else ''} yet."))
        box.add_item(discord.ui.Separator())

        if mine is None:
            footer = f"-# You haven't earned any XP {'this week' if weekly else 'yet'}. Chat to get on the board."
        elif weekly:
            footer = f"-# You're **#{mine + 1}** this week with **{board[mine]['weekly_xp']:,}** XP"
        else:
            xp = board[mine]["xp"]
            footer = f"-# You're **#{mine + 1}** at level **{level_for_xp(xp)}** with **{xp:,}** XP"
        box.add_item(discord.ui.TextDisplay(footer))

        owner = viewer.id
        buttons = [
            PageButton(owner, max(page - 1, 0), weekly=weekly, slot="p", emoji="◀️", disabled=page == 0),
            discord.ui.Button(label=f"{page + 1} / {pages}", disabled=True, custom_id="tpcd:lb:at"),
            PageButton(owner, min(page + 1, pages - 1), weekly=weekly, slot="n", emoji="▶️",
                       disabled=page >= pages - 1),
        ]
        if mine is not None:
            buttons.append(PageButton(owner, "me", weekly=weekly, label="Find me", disabled=mine // PAGE_SIZE == page))
        box.add_item(discord.ui.ActionRow(*buttons))
        self.add_item(box)


async def _face(member: discord.Member | None) -> bytes | None:
    try:
        return await member.display_avatar.replace(size=256, format="png").read() if member else None
    except discord.HTTPException:
        return None


def _names(ids: list[int]) -> str:
    people = [f"<@{i}>" for i in ids]
    return " and ".join(filter(None, [", ".join(people[:-1]), people[-1]]))


class WinnersView(discord.ui.LayoutView):
    """Last week's winners, posted every Monday. The image has the numbers,
    the text has the pings."""

    def __init__(self, board: list, *, streak: int = 1, image: str | None = None) -> None:
        super().__init__(timeout=None)
        top = podium(board, places=WINNER_PLACES)[:WINNERS_SHOWN]
        self.winners = [r["user_id"] for _, r in top]
        first = [r["user_id"] for place, r in top if place == 1]
        best = top[0][1]["weekly_xp"]
        if len(first) > 1:
            lines = [f"## 🏆 {_names(first)} share first place!", f"**{best:,}** XP each."]
        else:
            lines = [f"## 🏆 {_names(first)} wins the week!", f"**{best:,}** XP"]
            if len(top) > 1:
                lines[1] += f", {best - top[1][1]['weekly_xp']:,} more than second place"
            lines[1] += f". That's **{streak} weeks in a row!**" if streak > 1 else "."
        if rest := self.winners[len(first):]:
            lines.append(f"Well played {_names(rest)}!")
        box = discord.ui.Container(accent_color=ACCENT)
        box.add_item(discord.ui.TextDisplay("\n".join(lines)))
        if image:
            box.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(image, description="Weekly winners podium")))
        else:
            box.add_item(discord.ui.TextDisplay("\n".join(
                f"{MEDALS[place - 1] if place <= len(MEDALS) else f'**#{place}**'} <@{r['user_id']}>{GAP}"
                f"**{r['weekly_xp']:,}** XP" for place, r in top)))
        total = sum(r["weekly_xp"] for r in board)
        who = "1 member" if len(board) == 1 else f"{len(board):,} members"
        box.add_item(discord.ui.TextDisplay(
            f"-# {who} earned {total:,} XP. Everyone is back at 0, next winners <t:{_next_reset()}:R>"))
        # Nobody owns this message, so everyone who clicks gets their own copy of the board.
        box.add_item(discord.ui.ActionRow(PageButton(0, 0, weekly=True, emoji="📊", label="This week's board")))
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
        self.week: dict | None = None  # loaded in cog_load, see WEEK_KEY
        self._week_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(PageButton)
        raw = await self.bot.db.kv_get(ANNOUNCE_KEY)
        if raw:
            self.announce = json.loads(raw)
        if raw := await self.bot.db.kv_get(WEEK_KEY):
            self.week = json.loads(raw)
        else:
            await self._save_week({"start": _this_monday().isoformat(), "first": True, "closed": None,
                                   "on": True, "channel": LEVELS_CHANNEL})
        self.weekly.start()

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(PageButton)
        self.weekly.cancel()

    # -- weeks ---------------------------------------------------------------

    async def _save_week(self, week: dict) -> None:
        await self.bot.db.kv_set(WEEK_KEY, json.dumps(week))
        self.week = week

    async def roll_week(self) -> None:
        """Start a new week if Monday has come. Also checked on every message,
        so nothing sent after midnight counts for the old week."""
        if self.week is None or self.week["start"] >= _this_monday().isoformat():
            return
        async with self._week_lock:
            monday = _this_monday().isoformat()
            if self.week["start"] < monday:
                old = self.week["start"]
                await self.bot.db.close_week(old)
                await self._save_week({**self.week, "start": monday, "closed": old, "first": False,
                                       "closed_first": self.week["first"]})
                log.info("Weekly XP reset, week of %s closed", old)

    @tasks.loop(minutes=1)
    async def weekly(self) -> None:
        # An exception escaping here would stop the loop for good.
        try:
            await self.roll_week()
            if self.week["closed"]:
                await self.post_winners()
        except Exception:
            log.exception("Weekly XP check failed")

    @weekly.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def post_winners(self) -> None:
        """Announce the closed week. If Discord is down, the next minute tries again, for a day."""
        guild = self.bot.get_guild(TPCD_GUILD_ID)
        if guild is None:
            return
        week = date.fromisoformat(self.week["closed"])
        present = {m.id for m in guild.members if not m.bot}
        board = ranked(await self.bot.db.week_results(week.isoformat()), present, "weekly_xp")
        channel = guild.get_channel(self.week["channel"])
        if board and self.week["on"] and channel is None:
            log.warning("The weekly winners channel is gone, nothing was posted")
        elif board and self.week["on"]:
            view, files = await self.winners_post(guild, board, week, first=self.week.get("closed_first", False))
            users = [discord.Object(uid) for uid in view.winners]
            try:
                await channel.send(view=view, files=files, allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=users))
            except discord.HTTPException as e:
                late = time.time() - day_start(date.fromisoformat(self.week["start"]), config.tz) > 86400
                log.warning("Couldn't post the weekly winners%s: %s", ", giving up" if late else "", e)
                if not late and not isinstance(e, (discord.Forbidden, discord.NotFound)):
                    return
        await self._save_week({**self.week, "closed": None})

    async def winners_post(self, guild: discord.Guild, board: list, week: date, *,
                           first: bool = False) -> tuple[WinnersView, list[discord.File]]:
        end = week + timedelta(days=6)
        when = ("First count, so more than one week" if first else
                f"{week.day} {week:%B} to {end.day} {end:%B}")
        top = podium(board, places=WINNER_PLACES)[:WINNERS_SHOWN]
        tops, streak = await self.bot.db.weekly_tops(), 1
        while top[0][1]["user_id"] in tops.get((week - timedelta(days=7 * streak)).isoformat(), ()):
            streak += 1
        try:
            people = [guild.get_member(r["user_id"]) for _, r in top]
            faces = await asyncio.gather(*(_face(m) for m in people))
            image = await asyncio.to_thread(render_winners_card, [
                Winner(place, without_club(m.display_name) if m else "?", face, r["weekly_xp"], level_for_xp(r["xp"]))
                for (place, r), m, face in zip(top, people, faces)
            ], when)
        except Exception:  # a plain post beats no post
            log.exception("Couldn't draw the weekly winners")
            return WinnersView(board, streak=streak), []
        return (WinnersView(board, streak=streak, image="attachment://winners.png"),
                [discord.File(image, filename="winners.png")])

    # -- earning XP --------------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.guild.id != TPCD_GUILD_ID:
            return
        if message.author.bot or message.webhook_id or message.type not in XP_TYPES or not earns_xp(message.channel):
            return
        now = time.monotonic()
        uid = message.author.id
        if now - self._last.get(uid, -COOLDOWN) < COOLDOWN:
            return
        self._last[uid] = now
        if len(self._last) > 5000:  # forget people whose cooldown is long over
            self._last = {k: v for k, v in self._last.items() if now - v < COOLDOWN}
        await self.roll_week()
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
        await self.roll_week()
        present = {m.id for m in guild.members if not m.bot}
        return ranked(await self.bot.db.all_xp(), present, key)

    def leaderboard_view(self, guild: discord.Guild, board: list, viewer: discord.abc.User,
                         page: int | str, *, weekly: bool = False) -> LeaderboardView:
        if page == "me":
            page = next((i for i, r in enumerate(board) if r["user_id"] == viewer.id), 0) // PAGE_SIZE
        return LeaderboardView(guild, board, viewer, int(page), weekly=weekly)

    async def flip(self, interaction: discord.Interaction, owner: int, page: int | str, *,
                   weekly: bool = False) -> None:
        board = await self.board(interaction.guild, "weekly_xp" if weekly else "xp")
        view = self.leaderboard_view(interaction.guild, board, interaction.user, page, weekly=weekly)
        none = discord.AllowedMentions.none()
        if interaction.user.id == owner:
            await interaction.response.edit_message(view=view, allowed_mentions=none)
        else:
            await interaction.response.send_message(view=view, ephemeral=True, allowed_mentions=none)

    async def rank_card(self, member: discord.Member) -> RankCard:
        await self.roll_week()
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
        return RankCard(
            name=member.display_name, avatar=await _face(member), level=level, xp=xp,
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

    leaderboard = app_commands.Group(name="leaderboard", description="Server XP and Brawl Stars rankings", guild_only=True)

    @leaderboard.command(name="normal", description="Everyone ranked by total XP")
    @app_commands.describe(page="Page to open (10 members per page)")
    async def leaderboard_normal(self, interaction: discord.Interaction,
                                 page: app_commands.Range[int, 1, 1000] | None = None) -> None:
        board = await self.board(interaction.guild)
        view = self.leaderboard_view(interaction.guild, board, interaction.user, (page or 1) - 1)
        await interaction.response.send_message(view=view, allowed_mentions=discord.AllowedMentions.none())

    @leaderboard.command(name="weekly", description="Everyone ranked by XP earned this week")
    @app_commands.describe(page="Page to open (10 members per page)")
    async def leaderboard_weekly(self, interaction: discord.Interaction,
                                 page: app_commands.Range[int, 1, 1000] | None = None) -> None:
        board = await self.board(interaction.guild, "weekly_xp")
        view = self.leaderboard_view(interaction.guild, board, interaction.user, (page or 1) - 1, weekly=True)
        await interaction.response.send_message(view=view, allowed_mentions=discord.AllowedMentions.none())

    # The Brawl Stars boards live in the boards cog; a group can't be split over two cogs.

    @leaderboard.command(name="trophies", description="Brawl Stars: most trophies across the TPCD clubs")
    @app_commands.describe(page="Page to open (10 members per page)")
    async def leaderboard_trophies(self, interaction: discord.Interaction,
                                   page: app_commands.Range[int, 1, 1000] | None = None) -> None:
        await self.bot.get_cog("Boards").show(interaction, "trophies", (page or 1) - 1)

    @leaderboard.command(name="ranked", description="Brawl Stars: highest ranked across the TPCD clubs")
    @app_commands.describe(page="Page to open (10 members per page)")
    async def leaderboard_ranked(self, interaction: discord.Interaction,
                                 page: app_commands.Range[int, 1, 1000] | None = None) -> None:
        await self.bot.get_cog("Boards").show(interaction, "ranked", (page or 1) - 1)

    @leaderboard.command(name="push", description="Brawl Stars: most trophies gained across the TPCD clubs")
    @app_commands.describe(period="How far back to count (default: this week)",
                           page="Page to open (10 members per page)")
    @app_commands.choices(period=[app_commands.Choice(name=text.capitalize(), value=key)
                                  for key, text in PERIODS.items()])
    async def leaderboard_push(self, interaction: discord.Interaction, period: str = "week",
                               page: app_commands.Range[int, 1, 1000] | None = None) -> None:
        await self.bot.get_cog("Boards").show(interaction, period, (page or 1) - 1)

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
        # Amari's weekly XP belongs to its own week, so it's only right until our first reset.
        weekly = self.week is None or self.week["first"]
        await self.bot.db.import_xp(result.rows, time.time(), weekly=weekly)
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
        if not weekly:
            lines.append("Weekly XP wasn't touched, because the bot already runs its own weeks.")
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

    @xp.command(name="weekly", description="Turn the Monday post with the weekly winners on or off")
    @app_commands.describe(on="Post the top 5 every Monday at 12 AM. The weekly board resets either way",
                           channel="Where to post them (leave empty to keep the current channel)")
    @staff_only()
    async def xp_weekly(self, interaction: discord.Interaction, on: bool,
                        channel: discord.TextChannel | None = None) -> None:
        target = channel or interaction.guild.get_channel(self.week["channel"])
        if on and target is None:
            await interaction.response.send_message("The old channel is gone, so pick a channel too.", ephemeral=True)
            return
        if on and not target.permissions_for(interaction.guild.me).send_messages:
            await interaction.response.send_message(f"I can't post in {target.mention}.", ephemeral=True)
            return
        await self._save_week({**self.week, "on": on, "channel": target.id if target else self.week["channel"]})
        when = f"<t:{_next_reset()}:F>"
        await interaction.response.send_message(
            f"The weekly winners get posted in {target.mention}. Next time: {when}." if on else
            f"The weekly winners won't be posted. The weekly board still resets {when}.", ephemeral=True)

    @xp.command(name="winners", description="See what the weekly winners post would look like right now")
    @staff_only()
    async def xp_winners(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        board = await self.board(interaction.guild, "weekly_xp")
        if not board:
            await interaction.followup.send("Nobody has earned XP this week yet.", ephemeral=True)
            return
        view, files = await self.winners_post(interaction.guild, board, date.fromisoformat(self.week["start"]),
                                              first=self.week["first"])
        await interaction.followup.send(view=view, files=files, ephemeral=True,
                                        allowed_mentions=discord.AllowedMentions.none())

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
