"""Live overview of the TPCD clubs (replaces BrawlTools' /club-overview).

Every few minutes the bot pulls all clubs, saves a snapshot and edits the one
overview message in place. If the API is down the last snapshot stays up and
the "Updated" time simply gets older. Ranked tiers live on player profiles,
one request each, so those refresh in the background within the daily quota.

Each check is also compared with the previous one. The differences (joins,
leaves, promotions, setting changes) are stored in club_events and sent out
as a `club_changes` event, which the club logs cog posts.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..brawltools import ApiError, BrawlToolsClient
from ..checks import staff_only
from ..clubs import (
    CLUB_SIZE,
    CLUB_TAGS,
    TYPE_LABELS,
    ClubChanges,
    ClubSummary,
    clean_name,
    diff_club,
    link_moves,
    ranked_budget,
    ranked_distribution,
    ranked_tier,
    short_number,
    summarize,
)
from ..config import config

log = logging.getLogger(__name__)

# Seven clubs every 10 minutes is about 1,000 requests a day, which needs the
# free API key (3,000/day). Without one the 500/day anonymous limit allows 30.
REFRESH_MINUTES = 10 if config.brawltools_api_key else 30
RANKED_MAX_AGE = 3 * 3600
KV_KEY = "club_overview"
ACCENT = 0xF2B84B
EMOJI_DIR = Path(__file__).resolve().parent.parent / "data" / "assets" / "emojis"
GAP = "\u2003"  # em space: separates stats without punctuation
ROLE_EMOJI = {"president": "president", "vicePresident": "vice", "senior": "senior"}
ROSTER_LIMIT = 3200  # a message holds 4000 characters of text in total

# Plain emoji used until the custom ones are uploaded (or if that fails).
FALLBACK_EMOJI = {
    "trophy": "🏆", "required": "🎯", "members": "👥", "president": "👑",
    "vice": "⏫", "senior": "🔼", "megapig": "🐷",
    "join": "➡️", "leave": "⬅️", "promoted": "⬆️", "demoted": "⬇️",
}


def _safe(name: str) -> str:
    """Escape a player-chosen name; isolates stop RTL names scrambling the line."""
    return f"\u2068{discord.utils.escape_markdown(clean_name(name))}\u2069"


class Icons:
    def __init__(self) -> None:
        self._custom: dict[str, str] = {}

    async def sync(self, bot: commands.Bot) -> None:
        """Upload any missing icon as an application emoji (done once, ever)."""
        try:
            existing = {e.name: e for e in await bot.fetch_application_emojis()}
            for path in sorted(EMOJI_DIR.glob("*.png")):
                emoji = existing.get(path.stem) or await bot.create_application_emoji(
                    name=path.stem, image=path.read_bytes()
                )
                self._custom[path.stem] = str(emoji)
        except discord.HTTPException:
            log.warning("Could not sync application emojis", exc_info=True)

    def __getitem__(self, name: str) -> str:
        return self._custom.get(name) or FALLBACK_EMOJI.get(name) or name.capitalize()

    def rank(self, ranked: int | None) -> str:
        tier = ranked_tier(ranked)
        return f"{self[tier[0]]}\u00a0{tier[1]}".rstrip() if tier else ""


def _stat(icon: str, text: object) -> str:
    """Icon and value glued with a no-break space so they wrap as one."""
    return f"{icon}\u00a0{text}"


def _line(*parts: str) -> str:
    return GAP.join(filter(None, parts))


def _online(count: int) -> str:
    return _stat("🟢", f"{count}\u00a0online") if count else ""


def _club_url(tag: str) -> str:
    return f"https://brawltools.net/club/{tag}"


def _section(text: str, image_url: str | None) -> discord.ui.Item:
    if not image_url:
        return discord.ui.TextDisplay(text)
    return discord.ui.Section(text, accessory=discord.ui.Thumbnail(image_url))


def _badge_url(club: ClubSummary) -> str | None:
    return f"https://cdn.brawltools.net/club-badges/{club.badge_id}.png" if club.badge_id else None


def _spots(club: ClubSummary) -> str:
    return f"{club.open_spots} open" if club.open_spots else "full"


def _ranked_range(club: ClubSummary, icons: Icons) -> str:
    if club.ranked_low is None:
        return ""
    if club.ranked_low == club.ranked_high:
        return icons.rank(club.ranked_low)
    return f"{icons.rank(club.ranked_low)} to {icons.rank(club.ranked_high)}"


def club_text(club: ClubSummary, icons: Icons) -> str:
    lines = [
        f"### [{discord.utils.escape_markdown(club.name)}]({_club_url(club.tag)})",
        _line(
            _stat(icons["trophy"], f"**{club.trophies:,}**"),
            _stat(icons["required"], f"{short_number(club.required)}+ to join"),
        ),
        _line(
            _stat(icons["members"], f"**{club.count}/{CLUB_SIZE}** {_spots(club)}"),
            _online(club.online),
        ),
        _line(
            _stat(icons["president"], _safe(club.president)),
            _stat(icons["vice"], club.vices) if club.vices else "",
            _stat(icons["senior"], club.seniors) if club.seniors else "",
        ),
        _line(
            _ranked_range(club, icons),
            _stat(icons["megapig"], f"{club.pig_wins} wins") if club.pig_played else "",
        ),
    ]
    return "\n".join(filter(None, lines))


def header_text(clubs: list[ClubSummary], ranks: list[int | None], icons: Icons) -> str:
    trophies = sum(c.trophies for c in clubs)
    members = sum(c.count for c in clubs)
    lines = [
        "# TPCD Clubs",
        _stat(icons["trophy"], f"**{trophies:,}** across {len(clubs)} clubs"),
        _line(
            _stat(icons["members"], f"**{members}/{len(clubs) * CLUB_SIZE}** members"),
            _online(sum(c.online for c in clubs)),
        ),
        f"Average **{short_number(trophies // len(clubs))}** per club, "
        f"**{short_number(trophies // max(1, members))}** per member",
        _line(*(_stat(icons[tier], f"{pct}%") for tier, pct in ranked_distribution(ranks))),
    ]
    return "\n".join(filter(None, lines))


class ClubPicker(discord.ui.Select):
    def __init__(self, cog: "ClubOverview", clubs: list[ClubSummary]) -> None:
        self.cog = cog
        super().__init__(
            custom_id="tpcd:clubs:pick",
            placeholder="See a club's full roster",
            options=[
                discord.SelectOption(
                    label=c.name[:100],
                    value=c.tag,
                    description=f"{c.trophies:,} trophies, {c.count}/{CLUB_SIZE} members",
                )
                for c in clubs
            ]
            or [discord.SelectOption(label="Loading", value="none")],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        club = next((c for c in self.cog.summaries() if c.tag == self.values[0]), None)
        if club is None:
            await interaction.response.send_message(
                "No data for that club yet, try again in a minute.", ephemeral=True
            )
            return
        # Re-sending the overview clears the picked option; Discord ignores a
        # second click on an option that is still selected.
        await interaction.response.edit_message(view=self.cog.build_view(interaction.guild))
        await interaction.followup.send(
            view=RosterView(club, self.cog.ranked_map(), self.cog.icons, self.cog.fetched_at(club.tag)),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class OverviewView(discord.ui.LayoutView):
    def __init__(self, cog: "ClubOverview", guild_icon: str | None = None) -> None:
        super().__init__(timeout=None)
        clubs = cog.summaries()
        box = discord.ui.Container(accent_color=ACCENT)
        if clubs:
            ranked = cog.ranked_map()
            ranks = [ranked.get(m["tag"]) for c in clubs for m in c.members]
            box.add_item(_section(header_text(clubs, ranks, cog.icons), guild_icon))
            for club in clubs:
                box.add_item(discord.ui.Separator())
                box.add_item(_section(club_text(club, cog.icons), _badge_url(club)))
            box.add_item(discord.ui.Separator())
            updated = int(min(cog.fetched_at(c.tag) for c in clubs))
            box.add_item(
                discord.ui.TextDisplay(
                    f"-# Updated <t:{updated}:R>, refreshes every {REFRESH_MINUTES} minutes. "
                    "Data from BrawlTools."
                )
            )
        box.add_item(discord.ui.ActionRow(ClubPicker(cog, clubs)))
        self.add_item(box)


class RosterView(discord.ui.LayoutView):
    def __init__(
        self, club: ClubSummary, ranked: dict[str, int | None], icons: Icons, fetched_at: float
    ) -> None:
        super().__init__(timeout=None)
        head = [f"## {discord.utils.escape_markdown(club.name)}"]
        if club.description:
            head.append(discord.utils.escape_markdown(club.description)[:300])
        low = club.members[-1]["trophies"] if club.members else 0
        high = club.members[0]["trophies"] if club.members else 0
        head += [
            f"`#{club.tag}`{GAP}{TYPE_LABELS.get(club.type, club.type)}{GAP}{short_number(club.required)}+ to join",
            f"{icons['trophy']} {short_number(low)} to {short_number(high)}"
            f"{GAP}{icons['members']} {club.count}/{CLUB_SIZE} {_spots(club)}",
        ]
        if club.pig_played:
            head.append(f"{icons['megapig']} {club.pig_wins} wins in {club.pig_played} Mega Pig games")

        rows, used = [], 0
        for place, m in enumerate(club.members, 1):
            parts = [
                f"`{place:>2}`",
                icons[tier[0]] if (tier := ranked_tier(ranked.get(m["tag"]))) else "",
                _safe(m["name"]),
                f"**{m['trophies']:,}**",
                icons[ROLE_EMOJI[m["role"]]] if m.get("role") in ROLE_EMOJI else "",
            ]
            row = " ".join(filter(None, parts))
            if used + len(row) + 1 > ROSTER_LIMIT:
                break
            rows.append(row)
            used += len(row) + 1

        box = discord.ui.Container(accent_color=ACCENT)
        box.add_item(_section("\n".join(head), _badge_url(club)))
        if rows:
            box.add_item(discord.ui.Separator())
            box.add_item(discord.ui.TextDisplay("\n".join(rows)))
        box.add_item(discord.ui.TextDisplay(f"-# Updated <t:{int(fetched_at)}:R>"))
        box.add_item(
            discord.ui.ActionRow(discord.ui.Button(label="Open on BrawlTools", url=_club_url(club.tag)))
        )
        self.add_item(box)


class ClubOverview(commands.Cog):
    club = app_commands.Group(name="club", description="TPCD club tools", guild_only=True)

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.icons = Icons()
        self.api: BrawlToolsClient | None = None
        self._snapshots: dict[str, tuple[dict, float]] = {}
        self._ranked: dict[str, tuple[int | None, float]] = {}
        # Posting and the background edit must not touch the message together.
        self._message_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        self._snapshots = await self.bot.db.club_snapshots()
        self._ranked = await self.bot.db.player_ranked()
        self.api = BrawlToolsClient(config.brawltools_api_key)
        self.bot.add_view(OverviewView(self))  # keeps the roster menu alive across restarts
        self.refresh.start()

    async def cog_unload(self) -> None:
        self.refresh.cancel()
        if self.api:
            await self.api.close()

    # -- cached data -------------------------------------------------------

    def ranked_map(self) -> dict[str, int | None]:
        return {tag: ranked for tag, (ranked, _) in self._ranked.items()}

    def fetched_at(self, tag: str) -> float:
        return self._snapshots[tag][1]

    def summaries(self) -> list[ClubSummary]:
        ranked = self.ranked_map()
        return [summarize(t, self._snapshots[t][0], ranked) for t in CLUB_TAGS if t in self._snapshots]

    # -- refreshing --------------------------------------------------------

    @tasks.loop(minutes=REFRESH_MINUTES)
    async def refresh(self) -> None:
        # An exception escaping here would stop the loop for good.
        try:
            changes = await self._refresh_clubs()
            await self.update_message()
            if await self._refresh_ranked():
                await self.update_message()
            if changes:
                # After the ranked refresh, so new members already have a rank.
                self.bot.dispatch("club_changes", changes)
        except Exception:
            log.exception("Club overview refresh failed")

    @refresh.before_loop
    async def _before_refresh(self) -> None:
        await self.bot.wait_until_ready()
        await self.icons.sync(self.bot)

    async def _refresh_clubs(self) -> list[ClubChanges]:
        changes: list[ClubChanges] = []
        for tag in CLUB_TAGS:
            try:
                data = await self.api.club(tag)
            except ApiError as e:
                log.warning("Club refresh: %s", e)
                continue
            if not data["members"]:
                # A real club always has its president, so this is a bad response.
                log.warning("Club refresh: %s came back with no members, ignored", tag)
                continue
            now = time.time()
            if previous := self._snapshots.get(tag):
                if events := diff_club(tag, previous[0], data):
                    changes.append(ClubChanges(tag, events, previous[1], now))
            self._snapshots[tag] = (data, now)
            await self.bot.db.save_club_snapshot(tag, data, now)
        return await self._record(changes)

    async def _record(self, changes: list[ClubChanges]) -> list[ClubChanges]:
        """Link moves between TPCD clubs, then store the events."""
        if not changes:
            return []
        events = [e for c in changes for e in c.events]
        players = sorted({e.player for e in events if e.player})
        linked = iter(
            link_moves(
                events,
                await self.bot.db.latest_club_events("leave", players),
                await self.bot.db.latest_club_events("join", players),
                time.time(),
            )
        )
        changes = [dataclasses.replace(c, events=[next(linked) for _ in c.events]) for c in changes]
        for c in changes:
            await self.bot.db.add_club_events([dataclasses.asdict(e) for e in c.events], c.at)
        return changes

    async def _refresh_ranked(self) -> int:
        now = time.time()
        tags = [m["tag"] for data, _ in self._snapshots.values() for m in data["members"]]
        missing = [t for t in tags if t not in self._ranked]
        stale = sorted(
            (t for t in tags if t in self._ranked and now - self._ranked[t][1] > RANKED_MAX_AGE),
            key=lambda t: self._ranked[t][1],
        )
        budget = ranked_budget(
            len(missing),
            len(stale),
            remaining=self.api.daily_remaining,
            seconds_to_reset=(self.api.daily_reset or now) - now,
            clubs=len(CLUB_TAGS),
            interval=REFRESH_MINUTES * 60,
        )
        done = failures = 0
        for tag in (missing + stale)[:budget]:
            try:
                ranked = (await self.api.player(tag)).get("ranked")
            except ApiError as e:
                if e.status == 404:
                    ranked = None  # remember it, so it isn't retried every cycle
                else:
                    log.warning("Ranked refresh: %s", e)
                    failures += 1
                    if e.status == 429 or failures >= 3:
                        break
                    continue
            self._ranked[tag] = (ranked, time.time())
            await self.bot.db.save_player_ranked(tag, *self._ranked[tag])
            done += 1
        if done:
            log.info("Ranked refresh: %d players updated", done)
        return done

    # -- the message -------------------------------------------------------

    async def _saved_message(self) -> discord.PartialMessage | None:
        raw = await self.bot.db.kv_get(KV_KEY)
        if not raw:
            return None
        saved = json.loads(raw)
        channel = self.bot.get_partial_messageable(saved["channel_id"], guild_id=saved["guild_id"])
        return channel.get_partial_message(saved["message_id"])

    def build_view(self, guild: discord.Guild | None) -> OverviewView:
        icon = guild.icon.with_size(256).url if guild and guild.icon else None
        return OverviewView(self, icon)

    async def update_message(self) -> None:
        async with self._message_lock:
            message = await self._saved_message()
            if message is None or not self._snapshots:
                return
            try:
                await message.edit(view=self.build_view(message.guild))
            except discord.NotFound:
                log.info("Club overview message was deleted, no longer updating it")
                await self.bot.db.kv_set(KV_KEY, None)
            except discord.HTTPException:
                log.warning("Could not edit the club overview", exc_info=True)

    @club.command(name="overview", description="Post the live club overview (moves it if already posted)")
    @app_commands.describe(channel="Where to post it, defaults to this channel")
    @staff_only()
    async def overview(
        self, interaction: discord.Interaction, channel: discord.TextChannel | None = None
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not self._snapshots:
            await interaction.followup.send("Club data is still loading, try again in a minute.")
            return
        target = channel or interaction.channel
        async with self._message_lock:
            old = await self._saved_message()
            try:
                posted = await target.send(
                    view=self.build_view(interaction.guild),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.Forbidden:
                await interaction.followup.send(
                    f"I need **View Channel** and **Send Messages** in {target.mention}."
                )
                return
            await self.bot.db.kv_set(
                KV_KEY,
                json.dumps(
                    {
                        "guild_id": interaction.guild_id,
                        "channel_id": target.id,
                        "message_id": posted.id,
                    }
                ),
            )
            if old is not None:
                try:
                    await old.delete()
                except discord.HTTPException:
                    log.info("Old club overview could not be deleted")
        await interaction.followup.send(
            f"Posted: {posted.jump_url}\nIt updates itself every {REFRESH_MINUTES} minutes. "
            "Delete the message to stop it."
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ClubOverview(bot))
