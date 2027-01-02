"""/team: find teammates (replaces BrawlTools' team search).

The post goes to #bs-chat with a Join button and can ping LFTeammates, which
members can't ping themselves. Everyone's linked account shows next to their
name, the host hears about every join, and a post closes after two hours.
Open posts are in kv under "teams", so they survive a restart.
"""
from __future__ import annotations

import json
import logging
import re
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from ..clubs import ranked_tier
from .club_overview import player_link
from .verification import ACCENT, GAP, GREEN, NONE

log = logging.getLogger(__name__)

TEAMS_KEY, PINGS_KEY = "teams", "team_pings"
TEAM_CHANNEL = 1287851979837542430  # 🤝🏻╰・bs-chat
TEAM_ROLE = 1372181510328680458  # 🎮〡・LFTeammates
OPEN_FOR = 2 * 3600
PING_EVERY = 12 * 3600  # #bs-chat's own rule: one ping per member every 12 hours
MODES = {"trophies": "Trophies", "ranked": "Ranked", "event": "Challenge or event", "friendly": "Friendly"}
ROOM = re.compile(r"https://link\.brawlstars\.com/[\w/?=&%.+-]{1,200}")
LINK = re.compile(r"https?://|www\.|discord\.(?:gg|com)|\.gg/", re.I)  # AutoMod doesn't check what a bot posts
GREY = 0x4E5058


class TeamButton(discord.ui.DynamicItem[discord.ui.Button], template=r"tpcd:team:(?P<action>join|close)"):
    def __init__(self, action: str) -> None:
        label, style = {"join": ("Join or leave", discord.ButtonStyle.success),
                        "close": ("Close", discord.ButtonStyle.secondary)}[action]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"tpcd:team:{action}"))
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]) -> "TeamButton":
        return cls(match["action"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if cog := interaction.client.get_cog("Teams"):
            await (cog.join if self.action == "join" else cog.close)(interaction)


class Teams(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.teams: dict[str, dict] = {}  # message id -> post
        self.pings: dict[str, float] = {}  # user id -> when they last pinged

    async def cog_load(self) -> None:
        self.teams = json.loads(await self.bot.db.kv_get(TEAMS_KEY) or "{}")
        self.pings = json.loads(await self.bot.db.kv_get(PINGS_KEY) or "{}")
        self.bot.add_dynamic_items(TeamButton)
        self.sweep.start()

    async def cog_unload(self) -> None:
        self.sweep.cancel()
        self.bot.remove_dynamic_items(TeamButton)

    async def _save(self) -> None:
        await self.bot.db.kv_set(TEAMS_KEY, json.dumps(self.teams))

    # -- the post ------------------------------------------------------------

    def _player(self, user_id: int) -> str:
        cog = self.bot.get_cog("Verification")
        accounts = sorted(cog.of(user_id), key=lambda a: -a.trophies) if cog else []
        if not accounts:
            return f"<@{user_id}>"
        a = accounts[0]
        tier = ranked_tier(a.ranked)
        return (f"<@{user_id}>{GAP}{player_link(a.name, a.tag)}{GAP}🏆 {a.trophies:,}"
                + (f"{GAP}best {tier[0].capitalize()} {tier[1]}".rstrip() if tier else ""))

    def view(self, team: dict, state: str = "open") -> discord.ui.LayoutView:
        """state is open, full, closed, expired or done (time's up, but it was full)."""
        left = team["spots"] - len(team["joined"])
        title = {"open": f"Looking for {left} teammate{'s' if left != 1 else ''}", "full": "Team is full", "done": "Team is full",
                 "closed": "Team search closed", "expired": "Team search ended"}[state]
        lines = [f"### {title}", f"**{MODES[team['mode']]}**" + (f"{GAP}{team['note']}" if team["note"] else ""), ""]
        lines += [f"{i}. {self._player(u)}" for i, u in enumerate([team["host"], *team["joined"]], 1)]
        if state == "open":
            lines += [f"{i}. Open spot" for i in range(len(team["joined"]) + 2, team["spots"] + 2)]
            lines.append(f"-# Closes <t:{int(team['until'])}:R>" + (f"{GAP}<@&{TEAM_ROLE}>" if team["ping"] else ""))
        if state == "full" and team["room"]:
            lines.append(f"**Room:** {team['room']}")
        view = discord.ui.LayoutView(timeout=None)
        box = discord.ui.Container(accent_color={"open": ACCENT, "full": GREEN, "done": GREEN}.get(state, GREY))
        box.add_item(discord.ui.TextDisplay("\n".join(lines)))
        if state in ("open", "full"):
            box.add_item(discord.ui.ActionRow(TeamButton("join"), TeamButton("close")))
        view.add_item(box)
        return view

    async def _edit(self, message_id: str, team: dict, state: str) -> None:
        channel = self.bot.get_channel(team["channel"])
        if channel is None:
            return
        try:
            await channel.get_partial_message(int(message_id)).edit(view=self.view(team, state), allowed_mentions=NONE)
        except discord.HTTPException as e:
            log.info("Team post %s couldn't be updated: %s", message_id, e)

    @tasks.loop(minutes=1)
    async def sweep(self) -> None:
        over = [k for k, t in self.teams.items() if t["until"] <= time.time()]
        for key in over:
            team = self.teams.pop(key)
            await self._edit(key, team, "expired" if len(team["joined"]) < team["spots"] else "done")
        if over:
            await self._save()

    @sweep.before_loop
    async def _before_sweep(self) -> None:
        await self.bot.wait_until_ready()

    # -- buttons ---------------------------------------------------------------

    async def _open(self, interaction: discord.Interaction) -> dict | None:
        team = self.teams.get(str(interaction.message.id))
        if team is None or team["until"] <= time.time():
            await interaction.response.send_message("This team search is over. Start your own with `/team`.", ephemeral=True)
            return None
        return team

    async def join(self, interaction: discord.Interaction) -> None:
        team, user = await self._open(interaction), interaction.user.id
        if team is None:
            return
        if user == team["host"]:
            await interaction.response.send_message("This is your own team. Use Close if you're done looking.", ephemeral=True)
            return
        leaving = user in team["joined"]
        if not leaving and len(team["joined"]) >= team["spots"]:
            await interaction.response.send_message("This team is already full.", ephemeral=True)
            return
        # No awaits between the check above and this, so two clicks can't take one spot.
        team["joined"].remove(user) if leaving else team["joined"].append(user)
        left = team["spots"] - len(team["joined"])
        await interaction.response.edit_message(view=self.view(team, "open" if left else "full"), allowed_mentions=NONE)
        again = user in team["told"]
        if not leaving and not again:
            team["told"].append(user)
        await self._save()
        if leaving or again:  # leaving and joining over and over shouldn't ping anyone
            return
        everyone = [team["host"], *team["joined"]]
        if left:
            text = f"<@{team['host']}>, <@{user}> joined your team. {left} spot{'s' if left > 1 else ''} left."
            pinged = [team["host"]]
        else:
            room = f"\nRoom: {team['room']}" if team["room"] else f"\n<@{team['host']}>, send them your room link."
            text, pinged = " ".join(f"<@{u}>" for u in everyone) + f"\nYour team is complete, have fun!{room}", everyone
        try:
            await interaction.channel.send(
                text, reference=interaction.message.to_reference(fail_if_not_exists=False),
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, replied_user=False,
                                                         users=[discord.Object(u) for u in pinged]),
                delete_after=900 if left else None)
        except discord.HTTPException:
            log.warning("Couldn't announce a join", exc_info=True)

    async def close(self, interaction: discord.Interaction) -> None:
        team = await self._open(interaction)
        if team is None:
            return
        if interaction.user.id != team["host"] and not interaction.user.guild_permissions.manage_messages:
            await interaction.response.send_message("Only the host can close this.", ephemeral=True)
            return
        self.teams.pop(str(interaction.message.id), None)
        await interaction.response.edit_message(view=self.view(team, "closed"), allowed_mentions=NONE)
        await self._save()

    # -- the command -------------------------------------------------------------

    @app_commands.command(name="team", description="Find teammates for Brawl Stars")
    @app_commands.describe(mode="What you're playing", spots="How many teammates you need (default 2)",
                           note="Map, brawlers, rank you're after...", room="Your room's invite link, shown once the team is full",
                           ping="Ping LFTeammates, once every 12 hours (default: yes)")
    @app_commands.choices(mode=[app_commands.Choice(name=label, value=key) for key, label in MODES.items()])
    @app_commands.guild_only()
    async def team(self, interaction: discord.Interaction, mode: str, spots: app_commands.Range[int, 1, 4] = 2,
                   note: app_commands.Range[str, 1, 150] | None = None, room: str | None = None, ping: bool = True) -> None:
        if room is not None and not ROOM.fullmatch(room.strip()):
            await interaction.response.send_message(
                "That isn't a Brawl Stars room link. In the game, tap Invite, copy the link and paste it here. "
                "It starts with `https://link.brawlstars.com/`.", ephemeral=True)
            return
        if note is not None and LINK.search(note):
            await interaction.response.send_message(
                "Links don't go in the note. Use the `room` option for your room's link.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        user, now = interaction.user.id, time.time()
        next_ping = self.pings.get(str(user), 0) + PING_EVERY
        pinging = ping and next_ping <= now
        # One open post per member: a new one replaces the last.
        for key in [k for k, t in self.teams.items() if t["host"] == user]:
            await self._edit(key, self.teams.pop(key), "closed")
        note = discord.utils.escape_markdown(" ".join((note or "").split()))
        team = {"host": user, "mode": mode, "spots": spots, "note": note, "room": (room or "").strip(), "joined": [], "told": [],
                "ping": pinging, "until": now + OPEN_FOR}
        channel = interaction.guild.get_channel(TEAM_CHANNEL) or interaction.channel
        team["channel"] = channel.id
        try:
            posted = await channel.send(view=self.view(team), allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[discord.Object(TEAM_ROLE)] if pinging else False))
        except discord.HTTPException:
            log.warning("Couldn't post a team search", exc_info=True)
            await interaction.followup.send(f"I couldn't post in {channel.mention}.", ephemeral=True)
            await self._save()
            return
        self.teams[str(posted.id)] = team
        if pinging:
            self.pings = {k: t for k, t in self.pings.items() if now - t < PING_EVERY} | {str(user): now}
            await self.bot.db.kv_set(PINGS_KEY, json.dumps(self.pings))
        await self._save()
        extra = f"\nNo ping this time, you can ping again <t:{int(next_ping)}:R>." if ping and not pinging else ""
        await interaction.followup.send(f"Posted: {posted.jump_url}{extra}", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Teams(bot))
