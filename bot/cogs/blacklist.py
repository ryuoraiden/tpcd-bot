"""/blacklist: tell staff when a listed player joins a club or links an account.

Joins come from the club overview's `club_changes`, links from the
verification cog's `account_linked`. The list is staff only and every reply
is private.
"""
from __future__ import annotations

import json
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands

from ..accounts import Account, parse_tag
from ..brawltools import ApiError
from ..checks import is_staff, staff_only
from ..clubs import ClubChanges
from .club_overview import club_names, player_link
from .verification import ACCENT, GAP, NONE, RED, card

log = logging.getLogger(__name__)

KEY = "blacklist_alerts"  # {"channel": id, "role": id | None}


class Blacklist(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _where(self) -> dict:
        return json.loads(await self.bot.db.kv_get(KEY) or "{}")

    def _in_club(self, tag: str) -> str:
        overview = self.bot.get_cog("ClubOverview")
        for club, (data, _) in (overview.snapshots() if overview else {}).items():
            if any(m["tag"] == tag for m in data["members"]):
                return club_names(self.bot).get(club, "")
        return ""

    async def _alert(self, row: dict, what: str) -> None:
        where = await self._where()
        channel = self.bot.get_channel(where.get("channel") or 0)
        if channel is None:
            return
        role = where.get("role")
        text = (f"### Blacklisted player\n**{player_link(row['name'] or row['tag'], row['tag'])}**{GAP}`{row['tag']}`\n"
                f"{what}\n**Reason:** {discord.utils.escape_markdown(row['reason'])}\n"
                f"-# Added by <@{row['added_by']}> <t:{int(row['added_at'])}:D>" + (f"{GAP}<@&{role}>" if role else ""))
        try:
            await channel.send(view=card(text, color=RED), allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[discord.Object(role)] if role else False))
        except discord.HTTPException:
            log.warning("Couldn't post a blacklist alert", exc_info=True)

    @commands.Cog.listener()
    async def on_club_changes(self, changes: list[ClubChanges]) -> None:
        listed = await self.bot.db.blacklist()
        for change in changes:
            for e in change.events:
                if e.kind == "join" and e.player in listed:
                    name = club_names(self.bot).get(change.tag, "a club")
                    await self._alert({**listed[e.player], "name": e.name or listed[e.player]["name"]}, f"Just joined **{name}**.")

    @commands.Cog.listener()
    async def on_account_linked(self, member: discord.Member, account: Account) -> None:
        if row := (await self.bot.db.blacklist()).get(account.tag):
            await self._alert({**row, "name": account.name or row["name"]}, f"Linked to {member.mention} on Discord.")

    # -- commands --------------------------------------------------------------

    blacklist = app_commands.Group(name="blacklist", description="Staff: players who shouldn't be in our clubs", guild_only=True,
                                   default_permissions=discord.Permissions(manage_guild=True))

    @blacklist.command(name="add", description="Put a player on the blacklist")
    @app_commands.describe(tag="Their player tag, like #ABC123XYZ", reason="Why, so other staff know")
    @staff_only()
    async def add(self, interaction: discord.Interaction, tag: str, reason: app_commands.Range[str, 1, 300]) -> None:
        parsed = parse_tag(tag)
        if parsed is None:
            await interaction.response.send_message("That doesn't look like a player tag.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        name, api = "", getattr(self.bot.get_cog("ClubOverview"), "api", None)
        try:
            name = (await api.player(parsed))["name"] if api else ""
        except ApiError as e:
            if e.status == 404:
                await interaction.followup.send(f"No player has the tag `{parsed}`.", ephemeral=True)
                return
        await self.bot.db.blacklist_add(parsed, name, " ".join(reason.split()), interaction.user.id, time.time())
        lines = [f"**{player_link(name or parsed, parsed)}** is on the blacklist."]
        if club := self._in_club(parsed):
            lines.append(f"⚠️ They're in **{club}** right now.")
        cog = self.bot.get_cog("Verification")
        if cog and (account := cog.links.get(parsed)):
            lines.append(f"They're linked to <@{account.user_id}> on Discord.")
        if not (await self._where()).get("channel"):
            lines.append("Nobody gets alerts yet. Pick a channel with `/blacklist alerts`.")
        await interaction.followup.send(view=card("\n".join(lines)), ephemeral=True, allowed_mentions=NONE)

    async def _listed(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not is_staff(interaction):  # the command's own check doesn't cover this
            return []
        rows = (await self.bot.db.blacklist()).values()
        return [app_commands.Choice(name=f"{r['name'] or '?'} ({r['tag']})"[:100], value=r["tag"]) for r in rows
                if current.lower() in f"{r['name']} {r['tag']}".lower()][:25]

    @blacklist.command(name="remove", description="Take a player off the blacklist")
    @app_commands.autocomplete(tag=_listed)
    @staff_only()
    async def remove(self, interaction: discord.Interaction, tag: str) -> None:
        gone = await self.bot.db.blacklist_remove(parse_tag(tag) or "")
        await interaction.response.send_message("Removed." if gone else "That player isn't on the blacklist.", ephemeral=True)

    @blacklist.command(name="list", description="Everyone on the blacklist")
    @staff_only()
    async def list_(self, interaction: discord.Interaction) -> None:
        rows = sorted((await self.bot.db.blacklist()).values(), key=lambda r: -r["added_at"])
        text, shown = "", 0
        for r in rows:
            club = self._in_club(r["tag"])
            line = (f"\n**{player_link(r['name'] or r['tag'], r['tag'])}**{GAP}`{r['tag']}`{f'{GAP}⚠️ in {club}' if club else ''}\n"
                    f"-# {discord.utils.escape_markdown(r['reason'][:120])}{GAP}<@{r['added_by']}> <t:{int(r['added_at'])}:d>")
            if len(text) + len(line) > 3500:
                break
            text, shown = text + line, shown + 1
        more = f"\n-# and {len(rows) - shown} more" if shown < len(rows) else ""
        await interaction.response.send_message(
            view=card(f"### Blacklist ({len(rows)}){text or chr(10) + 'Nobody is on it.'}{more}"), ephemeral=True, allowed_mentions=NONE)

    @blacklist.command(name="alerts", description="Where alerts go, and who gets pinged")
    @app_commands.describe(channel="A staff channel. Leave empty to turn alerts off", role="Role to ping (default: nobody)")
    @staff_only()
    async def alerts(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None,
                     role: discord.Role | None = None) -> None:
        if channel is None:
            await self.bot.db.kv_set(KEY, "{}")
            await interaction.response.send_message("Blacklist alerts are off.", ephemeral=True)
            return
        await self.bot.db.kv_set(KEY, json.dumps({"channel": channel.id, "role": role.id if role else None}))
        text = f"Alerts go to {channel.mention}" + (f" and ping {role.mention}." if role else ", without a ping.")
        if channel.permissions_for(interaction.guild.default_role).view_channel:
            text += "\n⚠️ Everyone can see that channel, including who's listed and why."
        await interaction.response.send_message(text, ephemeral=True, allowed_mentions=NONE)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Blacklist(bot))
