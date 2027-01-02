"""/highlights: posts that celebrate members. Both are off until staff turn them on.

Milestones: someone in our clubs passes a round number of trophies, or
reaches Legendary, Masters or Pro for the first time. What everyone had
already reached is saved when it's turned on, so nothing old gets posted and
nothing is posted twice.

Push winners: every Monday, a podium for the biggest trophy pushes of the
week, from the same midnight records as /club progress.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, timedelta

import discord
from discord import app_commands
from discord.ext import commands

from ..boards import Entry, build_board, club_members
from ..checks import staff_only
from ..clubs import TIERS, period_start, ranked_tier, report_day
from ..config import config
from ..levels import TPCD_GUILD_ID
from ..winners_card import Winner, render_winners_card
from .boards import BoardButton
from .club_overview import club_names, player_link
from .levels import _face
from .verification import ACCENT, GAP, NONE

log = logging.getLogger(__name__)

KEY = "highlights"  # {"milestones": channel id | None, "winners": channel id | None}
REACHED_KEY = "milestones_reached"  # {player tag: [trophies, tier index]}
UNKNOWN = -2  # tier index before their profile was read for the first time
FIRST, STEP = 50_000, 10_000
TOP_TIERS = range(TIERS.index("legendary"), len(TIERS))
SHOWN = 5


def trophy_mark(trophies: int) -> int:
    """123,456 -> 120,000. 0 below the first milestone."""
    return trophies // STEP * STEP if trophies >= FIRST else 0


def best_tier(profile: dict) -> int:
    tier = ranked_tier(max(profile.get("highestRanked") or 0, profile.get("ranked") or 0))
    return TIERS.index(tier[0]) if tier else -1


class Highlights(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.channels: dict[str, int | None] = {}
        self.reached: dict[str, list[int]] = {}

    async def cog_load(self) -> None:
        self.channels = json.loads(await self.bot.db.kv_get(KEY) or "{}")
        self.reached = json.loads(await self.bot.db.kv_get(REACHED_KEY) or "{}")

    @property
    def clubs(self):
        return self.bot.get_cog("ClubOverview")

    def _linked(self, tag: str) -> discord.Member | None:
        cog, guild = self.bot.get_cog("Verification"), self.bot.get_guild(TPCD_GUILD_ID)
        account = cog.links.get(tag) if cog else None
        return guild.get_member(account.user_id) if account and guild else None

    # -- milestones ------------------------------------------------------------

    def _new_milestones(self) -> list[tuple[str, dict, str]]:
        """(club, member, what they reached), and remember it.

        Until someone's profile was read once, we don't know their records, so
        what they have is only remembered. Profiles come from the ranked
        refresh, which gets to everyone within a few hours.
        """
        found = []
        for club, m in club_members(self.clubs.snapshots()):
            now = trophy_mark(m.get("trophies") or 0)
            old_mark, old_tier = self.reached.get(m["tag"], (now, UNKNOWN))
            mark, tier = max(old_mark, now), old_tier
            if profile := self.clubs.profiles.get(m["tag"]):
                mark = max(mark, trophy_mark(profile.get("highestTrophies") or 0))
                tier = max(tier, best_tier(profile))
            self.reached[m["tag"]] = [mark, tier]
            if old_tier == UNKNOWN:
                continue
            if mark > old_mark:
                found.append((club, m, f"passed **{mark:,}** trophies"))
            if tier > old_tier and tier in TOP_TIERS:
                found.append((club, m, f"reached **{TIERS[tier].capitalize()}** for the first time"))
        return found

    @commands.Cog.listener()
    async def on_clubs_refreshed(self) -> None:
        if not self.channels.get("milestones") or self.clubs is None:
            return
        try:
            before = json.dumps(self.reached)
            found = self._new_milestones()
            if json.dumps(self.reached) != before:
                await self.bot.db.kv_set(REACHED_KEY, json.dumps(self.reached))
            if found and (channel := self.bot.get_channel(self.channels["milestones"])):
                await self._post_milestones(channel, found)
        except Exception:
            log.exception("Milestones failed")

    async def _post_milestones(self, channel, found: list[tuple[str, dict, str]]) -> None:
        names = club_names(self.bot)
        for i in range(0, len(found), 10):
            box, people = discord.ui.Container(accent_color=ACCENT), []
            for club, m, what in found[i:i + 10]:
                member = self._linked(m["tag"])
                if member:
                    people.append(member)
                text = (f"🎉 **{player_link(m.get('name') or '?', m['tag'])}** {what}!\n"
                        f"-# {names.get(club, '')}{GAP}🏆 {m.get('trophies') or 0:,}" + (f"{GAP}{member.mention}" if member else ""))
                icon = (m.get("icon") or {}).get("id")
                box.add_item(discord.ui.Section(text, accessory=discord.ui.Thumbnail(
                    f"https://cdn.brawltools.net/player-icons/{icon}.png")) if icon else discord.ui.TextDisplay(text))
            view = discord.ui.LayoutView(timeout=None)
            view.add_item(box)
            await channel.send(view=view, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=people))

    # -- push winners ------------------------------------------------------------

    async def week_gains(self, monday: date, *, running: bool = False) -> list[Entry]:
        """What everyone gained in the week from `monday`, best first. A week
        that's over ends at the next Monday's records, the running one now."""
        snapshots = self.clubs.snapshots()
        tags = [m["tag"] for _, m in club_members(snapshots)]
        since, until = monday.isoformat(), (monday + timedelta(days=7)).isoformat()
        firsts = await self.bot.db.first_member_trophies(since, tags)
        if not running:
            ends = {t: r for t, r in (await self.bot.db.first_member_trophies(until, tags)).items() if r[0] == until}
            firsts = {t: r for t, r in firsts.items() if r[0] < until and t in ends}
            snapshots = {c: ({**d, "members": [{**m, "trophies": ends[m["tag"]][2]} for m in d["members"] if m["tag"] in firsts]}, at)
                         for c, (d, at) in snapshots.items()}
        return build_board("week", snapshots, firsts=firsts, since=since)

    async def winners_post(self, rows: list[Entry], monday: date) -> tuple[discord.ui.LayoutView, list[discord.File]]:
        top, names = rows[:SHOWN], club_names(self.bot)
        first = top[0]
        lines = [f"## 🏆 {player_link(first.name, first.tag)} pushed the most this week!", f"**+{first.gain:,}** trophies"]
        if len(top) > 1:
            lines[1] += f", {first.gain - top[1].gain:,} more than second place"
        lines[1] += "."
        members = [self._linked(e.tag) for e in top]
        if people := [m for m in members if m]:
            lines.append(f"Well played {' '.join(m.mention for m in people)}!")
        icons = {m["tag"]: (m.get("icon") or {}).get("id") for _, m in club_members(self.clubs.snapshots())}

        async def face(e: Entry, member) -> bytes | None:
            own = await _face(member)
            return own or (await self.clubs.api.image(f"player-icons/{icons[e.tag]}.png") if icons.get(e.tag) else None)

        end, files = monday + timedelta(days=6), []
        box = discord.ui.Container(accent_color=ACCENT)
        box.add_item(discord.ui.TextDisplay("\n".join(lines)))
        try:
            faces = await asyncio.gather(*(face(e, m) for e, m in zip(top, members)))
            image = await asyncio.to_thread(
                render_winners_card,
                [Winner(i, e.name, f, e.gain, 0, f"{names.get(e.club, '')}   {e.trophies:,} total") for i, (e, f) in enumerate(zip(top, faces), 1)],
                f"{monday.day} {monday:%B} to {end.day} {end:%B}", title="BIGGEST PUSHES", sign="+", unit="")
            files = [discord.File(image, filename="push.png")]
            box.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem("attachment://push.png", description="Biggest pushes of the week")))
        except Exception:  # a plain post beats no post
            log.exception("Couldn't draw the push winners")
            box.add_item(discord.ui.TextDisplay("\n".join(f"{i}. **{player_link(e.name, e.tag)}**{GAP}+{e.gain:,}" for i, e in enumerate(top, 1))))
        box.add_item(discord.ui.TextDisplay(f"-# {len(rows)} members gained {sum(e.gain for e in rows):,} trophies together"))
        box.add_item(discord.ui.ActionRow(BoardButton("week", 0, 0, emoji="📊", label="This week's pushes")))
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(box)
        view.people = people
        return view, files

    @commands.Cog.listener()
    async def on_club_new_day(self, day: date) -> None:
        if day.weekday() != 0 or not self.channels.get("winners"):
            return
        try:
            channel = self.bot.get_channel(self.channels["winners"])
            rows = await self.week_gains(day - timedelta(days=7))
            if channel and rows:
                view, files = await self.winners_post(rows, day - timedelta(days=7))
                await channel.send(view=view, files=files, allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=view.people))
        except Exception:
            log.exception("Push winners failed")

    # -- commands --------------------------------------------------------------

    highlights = app_commands.Group(name="highlights", description="Staff: posts that celebrate members", guild_only=True,
                                    default_permissions=discord.Permissions(manage_guild=True))

    async def _set(self, interaction: discord.Interaction, what: str, channel: discord.TextChannel | None, text: str) -> None:
        if channel and not channel.permissions_for(interaction.guild.me).send_messages:
            await interaction.response.send_message(f"I can't send messages in {channel.mention}.", ephemeral=True)
            return
        self.channels[what] = channel.id if channel else None
        await self.bot.db.kv_set(KEY, json.dumps(self.channels))
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NONE)

    @highlights.command(name="milestones", description="Congratulate members on trophy and ranked milestones")
    @app_commands.describe(channel="Where to post. Leave empty to turn it off")
    @staff_only()
    async def milestones(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
        if channel and not self.channels.get("milestones"):
            self.reached = {}  # start from where everyone is now
            if self.clubs:
                self._new_milestones()
            await self.bot.db.kv_set(REACHED_KEY, json.dumps(self.reached))
        await self._set(interaction, "milestones", channel,
                        f"Milestones go to {channel.mention}: every {STEP:,} trophies from {FIRST:,} on, and the first time "
                        "someone reaches Legendary, Masters or Pro. Only new ones from now on." if channel else "Milestone posts are off.")

    @highlights.command(name="winners", description="Post the week's biggest trophy pushes every Monday")
    @app_commands.describe(channel="Where to post. Leave empty to turn it off")
    @staff_only()
    async def winners(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
        await self._set(interaction, "winners", channel,
                        f"The biggest pushes go to {channel.mention} every Monday, right after midnight." if channel else
                        "The Monday push post is off.")

    @highlights.command(name="preview", description="See the Monday push post with this week's numbers so far")
    @staff_only()
    async def preview(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        monday = period_start(report_day(time.time(), config.tz), "week")
        rows = await self.week_gains(monday, running=True) if self.clubs and self.clubs.snapshots() else []
        if not rows:
            await interaction.followup.send("Nobody has gained trophies this week yet.", ephemeral=True)
            return
        view, files = await self.winners_post(rows, monday)
        await interaction.followup.send(view=view, files=files, ephemeral=True, allowed_mentions=NONE)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Highlights(bot))
