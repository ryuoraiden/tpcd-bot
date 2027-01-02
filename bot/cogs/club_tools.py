"""/club inactive, unlinked and history: answers for staff from what the bot
already keeps, so none of them costs an API request. Every reply is private.
"""
from __future__ import annotations

import time

import discord
from discord import app_commands
from discord.ext import commands

from ..accounts import parse_tag
from ..boards import club_members
from ..clubs import CLUB_TAGS, ROLE_LABELS, clean_name, days_idle, report_day
from ..config import config
from .club_overview import club_names, player_link
from .verification import GAP, NONE, card

LIMIT = 3500  # text per message, Discord allows 4000
EVENTS_SHOWN = 20
ROLES = {key.lower(): label for key, label in ROLE_LABELS.items()}  # older BrawlTools records say "vicepresident"
NO_DATA = "No club data yet, try again in a minute."


def fit(lines: list[str], room: int = LIMIT) -> str:
    """As many lines as fit, and how many were left out."""
    shown, used = [], 0
    for line in lines:
        if used + len(line) + 1 > room:
            return "\n".join(shown) + f"\n-# and {len(lines) - len(shown)} more"
        shown.append(line)
        used += len(line) + 1
    return "\n".join(shown)


class ClubTools(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    def _members(self, club: str | None = None) -> list[tuple[str, dict]]:
        overview = self.bot.get_cog("ClubOverview")
        members = club_members(overview.snapshots()) if overview else []
        return [(c, m) for c, m in members if club is None or c == club]

    def _owner(self, tag: str) -> int | None:
        cog = self.bot.get_cog("Verification")
        account = cog.links.get(tag) if cog else None
        return account.user_id if account else None

    async def _people(self, interaction: discord.Interaction, club: str | None) -> list[tuple[str, dict]] | None:
        """The members to look at; None after telling them what's wrong."""
        if club is not None and club not in CLUB_TAGS:
            await interaction.response.send_message("Pick a club from the list.", ephemeral=True)
            return None
        members = self._members(club)
        if not members:
            await interaction.response.send_message(NO_DATA, ephemeral=True)
            return None
        return members

    async def inactive(self, interaction: discord.Interaction, days: int, club: str | None) -> None:
        if (members := await self._people(interaction, club)) is None:
            return
        history = await self.bot.db.trophy_history([m["tag"] for _, m in members])
        today, names, found = report_day(time.time(), config.tz), club_names(self.bot), []
        for c, m in members:
            idle = days_idle(history.get(m["tag"], []), m.get("trophies") or 0, today)
            if idle and idle[0] >= days:
                found.append((idle, c, m))
        found.sort(key=lambda f: (-f[0][0], f[0][1], f[2]["name"].lower()))
        lines = []
        for (idle, seen), c, m in found:
            owner = self._owner(m["tag"])
            parts = [f"**{player_link(m['name'], m['tag'])}**", f"{idle}{'' if seen else '+'} day{'s' if idle != 1 else ''}",
                     names.get(c, ""), ROLE_LABELS.get(m.get("role"), "") if m.get("role") != "member" else "",
                     f"<@{owner}>" if owner else ""]
            lines.append(GAP.join(filter(None, parts)))
        word = f"{days} day{'s' if days != 1 else ''}"
        text = (f"### No trophy change for {word} or more ({len(found)} of {len(members)})\n"
                + (fit(lines) if lines else "Nobody. Everyone has been playing.")
                + "\n-# Ranked and friendly games don't change trophies, so ask before you kick someone."
                + (" A + means it's been like that since the bot started watching them." if any(not s for (_, s), *_ in found) else ""))
        await interaction.response.send_message(view=card(text), ephemeral=True, allowed_mentions=NONE)

    async def unlinked(self, interaction: discord.Interaction, club: str | None) -> None:
        if (members := await self._people(interaction, club)) is None:
            return
        names, missing, lines = club_names(self.bot), 0, []
        for tag in CLUB_TAGS:
            there = [m for c, m in members if c == tag]
            without = sorted((m for m in there if self._owner(m["tag"]) is None), key=lambda m: -(m.get("trophies") or 0))
            missing += len(without)
            if club is None and there:
                lines.append(f"**{discord.utils.escape_markdown(names.get(tag, tag))}**{GAP}{len(without)} of {len(there)}")
            else:
                lines += [f"- {player_link(m['name'], m['tag'])}{GAP}`{m['tag']}`" for m in without]
        where = f" in {discord.utils.escape_markdown(names.get(club, club))}" if club else ""
        text = (f"### Not linked to Discord{where} ({missing} of {len(members)})\n"
                + (fit(lines) if missing else "Everyone is linked.")
                + ("\n-# Pick a club to see who." if missing and club is None else "")
                + "\n-# They can link themselves with `/verify`, or you can do it with `/verification link`.")
        await interaction.response.send_message(view=card(text), ephemeral=True, allowed_mentions=NONE)

    def player_choices(self, current: str) -> list[app_commands.Choice[str]]:
        current, names = current.lower().strip(), club_names(self.bot)
        found = [(c, m) for c, m in self._members() if current in f"{m['name']} {m['tag']}".lower()]
        found.sort(key=lambda f: (not f[1]["name"].lower().startswith(current), f[1]["name"].lower()))
        return [app_commands.Choice(name=f"{clean_name(m['name'])} ({names.get(c, '')})"[:100], value=m["tag"])
                for c, m in found[:25]]

    async def history(self, interaction: discord.Interaction, player: str) -> None:
        tag = parse_tag(player)
        if tag is None:
            await interaction.response.send_message("Pick a member from the list or enter a player tag.", ephemeral=True)
            return
        events, names = await self.bot.db.player_events(tag), club_names(self.bot)
        here = next(((c, m) for c, m in self._members() if m["tag"] == tag), None)
        if not events and here is None:
            await interaction.response.send_message(f"`{tag}` was never in our clubs, as far as the records go.", ephemeral=True)
            return

        def club(of: str) -> str:
            return f"**{discord.utils.escape_markdown(names.get(of, '#' + of))}**"

        def label(role: str) -> str:
            return ROLES.get((role or "").lower(), role or "?")

        name = here[1]["name"] if here else next((e["name"] for e, _ in events if e.get("name")), tag)
        head = [f"### {player_link(name, tag)}", f"`{tag}`{GAP}" + (
            f"{label(here[1].get('role'))} in {club(here[0])}" if here else "Not in our clubs right now")]
        if owner := self._owner(tag):
            head.append(f"Linked to <@{owner}>")
        if listed := (await self.bot.db.blacklist()).get(tag):
            head.append(f"⚠️ Blacklisted: {discord.utils.escape_markdown(listed['reason'])}")
        lines = []
        for e, at in events:
            if e["kind"] == "join":
                moved = e.get("other_club") and e["other_club"] != e["club"]
                what = f"Joined {club(e['club'])}" + (f" from {club(e['other_club'])}" if moved else "")
            elif e["kind"] == "leave":
                what = f"Left {club(e['club'])}" + (f" for {club(e['other_club'])}" if e.get("other_club") else "")
            elif e["kind"] == "role":
                what = f"{label(e.get('old'))} to {label(e.get('new'))} in {club(e['club'])}"
            else:
                continue
            lines.append(f"<t:{int(at)}:d>{GAP}{what}")
        joins = sum(e["kind"] == "join" for e, _ in events)
        text = "\n".join(head) + "\n\n" + (fit(lines[:EVENTS_SHOWN], LIMIT - 600) if lines else "No joins or leaves on record.")
        if len(lines) > EVENTS_SHOWN:
            text += f"\n-# and {len(lines) - EVENTS_SHOWN} older"
        if joins > 1:
            text += f"\n-# Joined one of our clubs {joins} times"
        await interaction.response.send_message(view=card(text), ephemeral=True, allowed_mentions=NONE)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ClubTools(bot))
