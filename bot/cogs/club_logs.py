"""Club logs: joins, leaves, promotions and club setting changes (replaces
BrawlTools' /clublogs).

The club overview cog checks every club on a timer, works out what changed
and dispatches `club_changes`. This cog only decides where that goes and how
it looks: one message per club per check, with that club's badge.
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta

import discord
from discord import app_commands
from discord.ext import commands

from ..checks import staff_only
from ..clubs import (
    CLUB_SIZE,
    CLUB_TAGS,
    ROLE_LABELS,
    ROLE_ORDER,
    TYPE_LABELS,
    ClubChanges,
    ClubEvent,
    ClubSummary,
    short_number,
)
from .club_overview import (
    ACCENT,
    REFRESH_MINUTES,
    Icons,
    _badge_url,
    _club_url,
    _safe,
    _stat,
    club_autocomplete,
    club_names,
)

log = logging.getLogger(__name__)

KV_KEY = "club_logs"  # {"guild_id": int, "channels": {club tag: channel id}}
JOINED, LEFT = 0x57F287, 0xED4245
TYPE_EMOJI = {"open": "🔓", "inviteOnly": "✉️", "closed": "🔒"}
CHUNK = 3000  # text per message; Discord allows 4000 in total
DOT = " · "


def _bold_club(tag: str, names: dict[str, str]) -> str:
    return f"**{discord.utils.escape_markdown(names.get(tag, '#' + tag))}**"


def _player(e: ClubEvent) -> str:
    """Bold name linking to their BrawlTools profile."""
    # Brackets in a name would end the link early; full-width ones look the same.
    name = _safe(e.name.replace("[", "［").replace("]", "］"))
    return f"**[{name}](https://brawltools.net/player/{e.player.lstrip('#')})**"


def _details(*parts: str) -> str:
    parts = tuple(filter(None, parts))
    return f"-# {DOT.join(parts)}" if parts else ""


def _duration(seconds: float) -> str:
    def plural(n: int, unit: str) -> str:
        return f"{n} {unit}" + ("s" if n != 1 else "")

    days = seconds / 86400
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} min"
    if days < 2:
        return plural(int(seconds // 3600), "hour")
    if days < 60:
        return plural(int(days), "day")
    if days < 730:
        return plural(int(days // 30.4), "month")
    return plural(int(days // 365), "year")


def event_lines(
    e: ClubEvent, at: float, names: dict[str, str], ranked: dict[str, int | None], icons: Icons
) -> list[str]:
    """A main line, plus small grey details under it when there are any."""
    trophies = _stat(icons["trophy"], f"{e.trophies:,}")
    if e.kind == "join":
        if e.other_club == e.club:
            what = "rejoined"
        elif e.other_club:
            what = f"joined from {_bold_club(e.other_club, names)}"
        else:
            what = "joined"
        return [f"{icons['join']} {_player(e)} {what}", _details(trophies, icons.rank(ranked.get(e.player)))]
    if e.kind == "leave":
        what = f"left for {_bold_club(e.other_club, names)}" if e.other_club else "left"
        return [
            f"{icons['leave']} {_player(e)} {what}",
            _details(
                trophies,
                ROLE_LABELS.get(e.old, "") if e.old != "member" else "",
                f"{_duration(at - e.joined_at)} in the club" if e.joined_at else "",
            ),
        ]
    if e.kind == "role":
        up = ROLE_ORDER.get(e.new, 0) > ROLE_ORDER.get(e.old, 0)
        verb = "promoted" if up else "demoted"
        return [f"{icons[verb]} {_player(e)} {verb} to **{ROLE_LABELS.get(e.new, e.new)}**"]
    if e.kind == "name":
        esc = discord.utils.escape_markdown
        return [f"✏️ Club renamed from {esc(e.old)} to **{esc(e.new)}**"]
    if e.kind == "type":
        return [
            f"{TYPE_EMOJI.get(e.new, '🚪')} Club changed from {TYPE_LABELS.get(e.old, e.old)} "
            f"to **{TYPE_LABELS.get(e.new, e.new)}**"
        ]
    if e.kind == "required":
        verb = "raised" if e.new > e.old else "lowered"
        return [
            f"{icons['required']} Requirement {verb} from {short_number(e.old)} "
            f"to **{short_number(e.new)}**"
        ]
    if e.kind == "description":
        if not e.new:
            return ["📝 Description removed"]
        return ["📝 New description", f"> {discord.utils.escape_markdown(e.new)[:400]}"]
    return []


def _chunks(blocks: list[str]) -> list[str]:
    chunks: list[list[str]] = [[]]
    used = 0
    for block in blocks:
        if chunks[-1] and used + len(block) + 1 > CHUNK:
            chunks.append([])
            used = 0
        chunks[-1].append(block)
        used += len(block) + 1
    return ["\n".join(c) for c in chunks if c]


def _members(club: ClubSummary) -> str:
    spots = club.open_spots
    room = "full" if not spots else f"{spots} spot{'s' if spots > 1 else ''} open"
    return f"-# {club.count}/{CLUB_SIZE} members, {room}"


class LogView(discord.ui.LayoutView):
    def __init__(self, texts: list[str], accent: int, badge: str | None) -> None:
        super().__init__(timeout=None)
        box = discord.ui.Container(accent_color=accent)
        if badge:
            box.add_item(discord.ui.Section(*texts, accessory=discord.ui.Thumbnail(badge)))
        else:
            for text in texts:
                box.add_item(discord.ui.TextDisplay(text))
        self.add_item(box)


def log_views(
    change: ClubChanges,
    club: ClubSummary | None,
    names: dict[str, str],
    ranked: dict[str, int | None],
    icons: Icons,
) -> list[LogView]:
    """The messages for one club's changes; long batches are split."""
    blocks = [
        "\n".join(filter(None, lines))
        for e in change.events
        if (lines := event_lines(e, change.at, names, ranked, icons))
    ]
    if not blocks:
        return []
    name = discord.utils.escape_markdown(club.name if club else names.get(change.tag, "#" + change.tag))
    header = f"### [{name}]({_club_url(change.tag)})"
    if club:
        header += "\n" + _members(club)
    footer = ""
    if change.at - change.since > 3 * REFRESH_MINUTES * 60:
        # The bot or the API was down, so these can't be pinned to the minute.
        footer = f"-# Sometime in the last {_duration(change.at - change.since)}"
    kinds = {e.kind for e in change.events}
    accent = JOINED if kinds == {"join"} else LEFT if kinds == {"leave"} else ACCENT
    badge = _badge_url(club) if club else None
    return [
        LogView(list(filter(None, [header, body, footer])), accent, badge) for body in _chunks(blocks)
    ]


def _overview(client: discord.Client):
    return client.get_cog("ClubOverview")


class ClubLogs(commands.Cog):
    clublogs = app_commands.Group(
        name="clublogs", description="Post TPCD club joins, leaves and changes", guild_only=True
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _load(self) -> dict | None:
        raw = await self.bot.db.kv_get(KV_KEY)
        return json.loads(raw) if raw else None

    async def _save(self, setup: dict) -> None:
        await self.bot.db.kv_set(KV_KEY, json.dumps(setup) if setup["channels"] else None)

    # -- posting -----------------------------------------------------------

    async def _post(self, setup: dict, tag: str, views: list[discord.ui.LayoutView], gone: set[int]) -> None:
        """Send a club's messages to its log channel; remember channels that are gone."""
        channel_id = setup["channels"].get(tag)
        if not channel_id or channel_id in gone:
            return
        channel = self.bot.get_partial_messageable(channel_id, guild_id=setup["guild_id"])
        for view in views:
            try:
                await channel.send(view=view, allowed_mentions=discord.AllowedMentions.none())
            except discord.NotFound:
                log.warning("Club log channel %s no longer exists, dropping it", channel_id)
                gone.add(channel_id)
                return
            except discord.HTTPException:
                log.warning("Could not post the club log for %s", tag, exc_info=True)
                return

    async def _forget(self, setup: dict, gone: set[int]) -> None:
        if gone:
            setup["channels"] = {t: c for t, c in setup["channels"].items() if c not in gone}
            await self._save(setup)

    @commands.Cog.listener()
    async def on_club_changes(self, changes: list[ClubChanges]) -> None:
        setup = await self._load()
        overview = _overview(self.bot)
        if not setup or overview is None:
            return
        clubs = {c.tag: c for c in overview.summaries()}
        names = club_names(self.bot)
        ranked = overview.ranked_map()
        gone: set[int] = set()
        for change in changes:
            views = log_views(change, clubs.get(change.tag), names, ranked, overview.icons)
            await self._post(setup, change.tag, views, gone)
        await self._forget(setup, gone)

    @commands.Cog.listener()
    async def on_club_new_day(self, day: date) -> None:
        """Monday's first check posts last week's trophy progression."""
        if day.weekday() != 0:
            return
        setup = await self._load()
        overview = _overview(self.bot)
        if not setup or overview is None:
            return
        gone: set[int] = set()
        for tag in CLUB_TAGS:
            if tag not in setup["channels"]:
                continue
            view = await overview.build_progress(
                tag, day - timedelta(days=7), title="Weekly trophy progression", span="during the week", end=day
            )
            if view is not None:
                await self._post(setup, tag, [view], gone)
        await self._forget(setup, gone)

    # -- commands ----------------------------------------------------------

    @clublogs.command(name="set", description="Post club changes in a channel")
    @app_commands.describe(channel="Where the logs go", club="Only this club. Leave empty for all of them")
    @app_commands.autocomplete(club=club_autocomplete)
    @staff_only()
    async def set_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel, club: str | None = None
    ) -> None:
        if club is not None and club not in CLUB_TAGS:
            await interaction.response.send_message("Pick a club from the list.", ephemeral=True)
            return
        perms = channel.permissions_for(interaction.guild.me)
        if not (perms.view_channel and perms.send_messages):
            await interaction.response.send_message(
                f"I need **View Channel** and **Send Messages** in {channel.mention}.", ephemeral=True
            )
            return
        setup = await self._load() or {"channels": {}}
        setup["guild_id"] = interaction.guild_id
        for tag in [club] if club else CLUB_TAGS:
            setup["channels"][tag] = channel.id
        await self._save(setup)
        which = club_names(self.bot)[club] if club else "every TPCD club"
        await interaction.response.send_message(
            f"Changes in {which} will be posted in {channel.mention}. "
            f"Clubs are checked every {REFRESH_MINUTES} minutes.",
            ephemeral=True,
        )

    @clublogs.command(name="stop", description="Stop posting club changes")
    @app_commands.describe(club="Only this club. Leave empty to stop all of them")
    @app_commands.autocomplete(club=club_autocomplete)
    @staff_only()
    async def stop(self, interaction: discord.Interaction, club: str | None = None) -> None:
        if club is not None and club not in CLUB_TAGS:
            await interaction.response.send_message("Pick a club from the list.", ephemeral=True)
            return
        setup = await self._load()
        if not setup or (club and club not in setup["channels"]):
            await interaction.response.send_message("That isn't being logged right now.", ephemeral=True)
            return
        for tag in [club] if club else CLUB_TAGS:
            setup["channels"].pop(tag, None)
        await self._save(setup)
        which = club_names(self.bot)[club] if club else "any club"
        await interaction.response.send_message(f"Stopped. Changes in {which} won't be posted.", ephemeral=True)

    @clublogs.command(name="show", description="See where each club's changes are posted")
    @staff_only()
    async def show(self, interaction: discord.Interaction) -> None:
        channels = ((await self._load()) or {}).get("channels", {})
        names = club_names(self.bot)
        lines = [
            f"**{discord.utils.escape_markdown(names[tag])}**: "
            + (f"<#{channels[tag]}>" if tag in channels else "off")
            for tag in CLUB_TAGS
        ]
        lines.append(f"-# Clubs are checked every {REFRESH_MINUTES} minutes.")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ClubLogs(bot))
