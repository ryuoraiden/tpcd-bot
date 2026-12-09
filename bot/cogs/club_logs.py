"""Club logs: joins, leaves, promotions and club setting changes (replaces
BrawlTools' /clublogs).

The club overview cog checks every club on a timer, works out what changed
and dispatches `club_changes`. This cog only decides where that goes and how
it looks: one message per club per check, with that club's badge.
"""
from __future__ import annotations

import json
import logging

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
    ROLE_EMOJI,
    Icons,
    _badge_url,
    _club_url,
    _line,
    _safe,
    _spots,
    _stat,
)

log = logging.getLogger(__name__)

KV_KEY = "club_logs"  # {"guild_id": int, "channels": {club tag: channel id}}
JOINED, LEFT = 0x57F287, 0xED4245
TYPE_EMOJI = {"open": "🔓", "inviteOnly": "✉️", "closed": "🔒"}
CHUNK = 3000  # text per message; Discord allows 4000 in total


def _bold_club(tag: str, names: dict[str, str]) -> str:
    return f"**{discord.utils.escape_markdown(names.get(tag, '#' + tag))}**"


def _player_link(tag: str) -> str:
    bare = tag.lstrip("#")
    return f"[#{bare}](https://brawltools.net/player/{bare})"


def _duration(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} min"
    if seconds < 2 * 86400:
        hours = int(seconds // 3600)
        return f"{hours} hour" + ("s" if hours > 1 else "")
    return f"{int(seconds // 86400)} days"


def event_line(
    e: ClubEvent, at: float, names: dict[str, str], ranked: dict[str, int | None], icons: Icons
) -> str:
    who = f"**{_safe(e.name)}**"
    trophies = _stat(icons["trophy"], f"{e.trophies:,}")
    if e.kind == "join":
        if e.other_club == e.club:
            what = "rejoined"
        elif e.other_club:
            what = f"joined from {_bold_club(e.other_club, names)}"
        else:
            what = "joined"
        return _line(f"📥 {who} {what}", trophies, icons.rank(ranked.get(e.player)), _player_link(e.player))
    if e.kind == "leave":
        what = "left"
        if e.other_club:
            what += f" for {_bold_club(e.other_club, names)}"
        if e.joined_at:
            what += f" after {_duration(at - e.joined_at)}"
        role = icons[ROLE_EMOJI[e.old]] if e.old in ROLE_EMOJI else ""
        return _line(f"📤 {who} {what}", trophies, role, _player_link(e.player))
    if e.kind == "role":
        up = ROLE_ORDER.get(e.new, 0) > ROLE_ORDER.get(e.old, 0)
        icon = f"{icons[ROLE_EMOJI[e.new]]} " if e.new in ROLE_EMOJI else ""
        label = ROLE_LABELS.get(e.new, e.new)
        return f"{'⬆️' if up else '⬇️'} {who} {'promoted' if up else 'demoted'} to {icon}{label}"
    if e.kind == "name":
        esc = discord.utils.escape_markdown
        return f"✏️ Club renamed from **{esc(e.old)}** to **{esc(e.new)}**"
    if e.kind == "type":
        return (
            f"{TYPE_EMOJI.get(e.new, '🚪')} Club is now **{TYPE_LABELS.get(e.new, e.new)}**, "
            f"was {TYPE_LABELS.get(e.old, e.old)}"
        )
    if e.kind == "required":
        verb = "raised" if e.new > e.old else "lowered"
        return _stat(
            icons["required"], f"Requirement {verb} to **{short_number(e.new)}**, was {short_number(e.old)}"
        )
    if e.kind == "description":
        if not e.new:
            return "📝 Description removed"
        return f"📝 New description\n> {discord.utils.escape_markdown(e.new)[:400]}"
    return ""


def _chunks(lines: list[str]) -> list[str]:
    chunks: list[list[str]] = [[]]
    used = 0
    for line in lines:
        if chunks[-1] and used + len(line) + 1 > CHUNK:
            chunks.append([])
            used = 0
        chunks[-1].append(line)
        used += len(line) + 1
    return ["\n".join(c) for c in chunks if c]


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
    lines = [l for e in change.events if (l := event_line(e, change.at, names, ranked, icons))]
    if not lines:
        return []
    name = discord.utils.escape_markdown(club.name if club else names.get(change.tag, "#" + change.tag))
    header = f"### [{name}]({_club_url(change.tag)})"
    if club:
        header += "\n" + _stat(icons["members"], f"**{club.count}/{CLUB_SIZE}** {_spots(club)}")
    footer = ""
    if change.at - change.since > 3 * REFRESH_MINUTES * 60:
        # The bot or the API was down, so these can't be pinned to the minute.
        footer = f"-# Happened between <t:{int(change.since)}:f> and <t:{int(change.at)}:f>"
    kinds = {e.kind for e in change.events}
    accent = JOINED if kinds == {"join"} else LEFT if kinds == {"leave"} else ACCENT
    badge = _badge_url(club) if club else None
    return [
        LogView(list(filter(None, [header, body, footer])), accent, badge) for body in _chunks(lines)
    ]


def _overview(client: discord.Client):
    return client.get_cog("ClubOverview")


def club_names(client: discord.Client) -> dict[str, str]:
    overview = _overview(client)
    names = {c.tag: c.name for c in overview.summaries()} if overview else {}
    return {tag: names.get(tag, f"TPCD club {i}") for i, tag in enumerate(CLUB_TAGS, 1)}


async def club_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    names = club_names(interaction.client)
    current = current.lower()
    return [
        app_commands.Choice(name=f"{names[tag]} #{tag}", value=tag)
        for i, tag in enumerate(CLUB_TAGS, 1)
        if current in f"{names[tag]} {tag} {i}".lower()
    ]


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
            channel_id = setup["channels"].get(change.tag)
            if not channel_id or channel_id in gone:
                continue
            channel = self.bot.get_partial_messageable(channel_id, guild_id=setup["guild_id"])
            for view in log_views(change, clubs.get(change.tag), names, ranked, overview.icons):
                try:
                    await channel.send(view=view, allowed_mentions=discord.AllowedMentions.none())
                except discord.NotFound:
                    log.warning("Club log channel %s no longer exists, dropping it", channel_id)
                    gone.add(channel_id)
                    break
                except discord.HTTPException:
                    log.warning("Could not post the club log for %s", change.tag, exc_info=True)
                    break
        if gone:
            setup["channels"] = {t: c for t, c in setup["channels"].items() if c not in gone}
            await self._save(setup)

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
