"""Link Brawl Stars accounts to members (replaces BrawlTools' verification).

Members link with their player tag, from the panel or /verify, and get their
club, position, trophy and ranked roles plus their nickname. After every club
check the bot compares all linked members with the game and fixes whatever
changed. Members without a linked account are never touched.

A tag alone is enough, like it was with BrawlTools, unless it's already linked
to someone else or belongs to a club's president or vice president. Then the
player has to switch to a given profile icon first. Staff can ask everyone
for that with /verification proof.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, replace

import discord
from discord import app_commands
from discord.ext import commands

from ..accounts import (
    BRAWLTOOLS_BOT_ID,
    CLUB_ROLES,
    MANAGER_ROLE,
    PROOF_ICONS,
    VERIFIED_ROLE,
    VERIFY_LOG_CHANNEL,
    Account,
    Plan,
    follows_game,
    main_account,
    parse_tag,
    pick_icon,
    placements,
    plan,
    read_verify_log,
    with_placement,
    with_profile,
)
from ..brawltools import ApiError
from ..checks import is_staff, staff_only
from ..clubs import CLUB_TAGS, ROLE_LABELS, clean_name, ranked_budget
from ..levels import TPCD_GUILD_ID
from .club_overview import REFRESH_MINUTES, club_names, player_link

log = logging.getLogger(__name__)

SETTINGS_KEY = "verification"  # {"sync": bool, "proof": "auto" | "always"}
CHECKS_KEY = "verification_checks"
MAX_ACCOUNTS = 3
PROFILE_MAX_AGE = 20 * 3600  # ranked and trophies of members outside our clubs
PROFILES_PER_CYCLE = 5
UPDATE_COOLDOWN = 60
CHECK_COOLDOWN = 10
LOOKUPS, LOOKUP_WINDOW = 12, 600  # per member, so nobody can burn the daily API quota
CHECK_TIME = 60 * 60  # how long an icon check can be finished
VIEW_TIMEOUT = 14 * 60  # Discord drops an ephemeral message's token after 15
ACCENT, GREEN, RED = 0xF2B84B, 0x57F287, 0xED4245
GAP = "\u2003"
NONE = discord.AllowedMentions.none()
PROOF_MODES = {"auto": "Only when it matters", "always": "Everyone"}
API_DOWN = "Brawl Stars data isn't available right now. Try again in a few minutes."


class Refused(Exception):
    """Something the member should read, not an error."""


@dataclass(frozen=True)
class Outcome:
    plan: Plan
    problem: str = ""


def _icon_url(icon: int | None) -> str | None:
    return f"https://cdn.brawltools.net/player-icons/{icon}.png" if icon else None


def _name(name: str) -> str:
    """Safe for bold text, whatever the player called themselves."""
    name = clean_name(name).replace("[", "［").replace("]", "］")
    return f"\u2068{discord.utils.escape_markdown(name)}\u2069"


def _link(account: Account) -> str:
    return f"**{player_link(account.name, account.tag)}**"


def _roles(ids) -> str:
    return " ".join(f"<@&{r}>" for r in sorted(ids))


def card(text: str, *, image: str | None = None, color: int = ACCENT, buttons=(),
         timeout: float | None = None) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=timeout)
    box = discord.ui.Container(accent_color=color)
    box.add_item(discord.ui.Section(text, accessory=discord.ui.Thumbnail(image)) if image
                 else discord.ui.TextDisplay(text))
    if buttons:
        box.add_item(discord.ui.ActionRow(*buttons))
    view.add_item(box)
    return view


class Click(discord.ui.Button):
    """A button that runs a function; for messages that don't outlive a restart."""

    def __init__(self, run, **kwargs) -> None:
        super().__init__(**kwargs)
        self._run = run

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._run(interaction)


# -- the panel -------------------------------------------------------------------


class TagModal(discord.ui.Modal, title="Link your Brawl Stars account"):
    def __init__(self, cog: "Verification") -> None:
        super().__init__()
        self.cog = cog
        self.tag = discord.ui.TextInput(placeholder="#ABC123XYZ", min_length=3, max_length=80)
        self.add_item(discord.ui.Label(
            text="Your player tag",
            description="Open your profile in the game. The tag is under your name and starts with #.",
            component=self.tag,
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.start(interaction, self.tag.value)


class PanelButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tpcd:bs:(?P<action>verify|accounts|update|check|other)",
):
    LOOKS = {
        "verify": ("Verify", "✅", discord.ButtonStyle.success),
        "accounts": ("My accounts", "👤", discord.ButtonStyle.secondary),
        "update": ("Update roles", "🔄", discord.ButtonStyle.secondary),
        # The last two are on the icon check, not the panel.
        "check": ("Check", None, discord.ButtonStyle.success),
        "other": ("Different account", None, discord.ButtonStyle.secondary),
    }

    def __init__(self, action: str) -> None:
        label, emoji, style = self.LOOKS[action]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"tpcd:bs:{action}"))
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button,
                             match: re.Match[str]) -> "PanelButton":
        return cls(match["action"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog: Verification | None = interaction.client.get_cog("Verification")  # type: ignore[assignment]
        if cog is None:
            return
        if self.action == "verify":
            await cog.open_verify(interaction)
        elif self.action == "other":
            await interaction.response.send_modal(TagModal(cog))
        elif self.action == "check":
            await cog.press_check(interaction)
        elif self.action == "accounts":
            await cog.show_accounts(interaction)
        else:
            await cog.run_update(interaction, interaction.user)


class PanelView(discord.ui.LayoutView):
    def __init__(self) -> None:
        super().__init__(timeout=None)
        box = discord.ui.Container(accent_color=GREEN)
        box.add_item(discord.ui.TextDisplay(
            "## Verify your Brawl Stars account\n"
            "Link your account to get your club, trophy and ranked roles. Your nickname becomes your "
            "in-game name, with your club in front if you're in one of ours.\n\n"
            "After that you don't have to do anything. Your roles change when your account does."
        ))
        box.add_item(discord.ui.Separator())
        box.add_item(discord.ui.TextDisplay(
            "**Where's my tag?**\n"
            "Open your profile in the game. It's under your name and starts with #, like `#ABC123XYZ`."
        ))
        box.add_item(discord.ui.ActionRow(PanelButton("verify"), PanelButton("accounts"), PanelButton("update")))
        box.add_item(discord.ui.TextDisplay(f"-# Stuck? Ask any <@&{MANAGER_ROLE}>."))
        self.add_item(box)


class Verification(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.links: dict[str, Account] = {}
        self.settings = {"sync": False, "proof": "auto"}
        self._sync_lock = asyncio.Lock()
        self._bad_nicks: dict[int, str] = {}  # nicknames Discord refused, not worth retrying
        self._last_update: dict[int, float] = {}
        self._last_check: dict[int, float] = {}
        self._checks: dict[int, dict] = {}  # unfinished icon checks: tag, name, icon, reason, until
        self._joined: set[int] = set()  # joined a club since the last sync
        self._lookups: dict[int, list[float]] = {}

    async def cog_load(self) -> None:
        self.links = {row["tag"]: Account(**row) for row in await self.bot.db.accounts()}
        if raw := await self.bot.db.kv_get(SETTINGS_KEY):
            self.settings.update(json.loads(raw))
        if raw := await self.bot.db.kv_get(CHECKS_KEY):
            self._checks = {int(u): c for u, c in json.loads(raw).items()}
        self.bot.add_dynamic_items(PanelButton)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(PanelButton)

    # -- data ------------------------------------------------------------------

    @property
    def clubs(self):
        return self.bot.get_cog("ClubOverview")

    def of(self, user_id: int) -> list[Account]:
        return [a for a in self.links.values() if a.user_id == user_id]

    async def _save(self, accounts: list[Account]) -> None:
        changed = [a for a in accounts if self.links.get(a.tag) != a]
        self._joined |= {a.user_id for a in changed
                         if a.club and (old := self.links.get(a.tag)) and old.club != a.club}
        if changed:
            self.links.update({a.tag: a for a in changed})
            await self.bot.db.save_accounts([asdict(a) for a in changed])

    async def _set(self, **settings) -> None:
        self.settings.update(settings)
        await self.bot.db.kv_set(SETTINGS_KEY, json.dumps(self.settings))

    async def _member_profile(self, member: discord.abc.User, tag: str) -> dict:
        """A profile read a member asked for, within their allowance."""
        now = time.monotonic()
        recent = [t for t in self._lookups.get(member.id, ()) if now - t < LOOKUP_WINDOW]
        if len(recent) >= LOOKUPS:
            raise Refused("That's a lot of tries in a short time. Take a break and try again in 10 minutes.")
        self._lookups[member.id] = [*recent, now]
        return await self._profile(tag)

    async def _profile(self, tag: str) -> dict:
        if self.clubs is None or self.clubs.api is None:
            raise Refused(API_DOWN)
        try:
            return await self.clubs.api.player(tag)
        except ApiError as e:
            if e.status == 404:
                raise Refused(f"No player has the tag `{tag}`. Check it in the game and try again.") from e
            log.warning("Verification: %s", e)
            raise Refused(API_DOWN) from e

    def _fresh(self, account: Account, profile: dict) -> Account:
        """Profile first, then our own club data, which also knows the position."""
        account = with_profile(account, profile, time.time())
        place = placements(self.clubs.snapshots()).get(account.tag)
        return with_placement(account, place) if place and place.club == account.club else account

    # -- roles and nickname ----------------------------------------------------

    async def sync_member(self, member: discord.Member, *, reset: bool = False) -> Outcome:
        """Make a member's roles and nickname match their linked accounts."""
        accounts = self.of(member.id)
        todo = plan((r.id for r in member.roles), member.nick, accounts, reset=reset, joined=member.id in self._joined)
        self._joined.discard(member.id)
        guild, reason, problem = member.guild, "Brawl Stars account", ""
        try:
            if add := [r for i in todo.add if (r := guild.get_role(i))]:
                await member.add_roles(*add, reason=reason)
            if remove := [r for i in todo.remove if (r := guild.get_role(i))]:
                await member.remove_roles(*remove, reason=reason)
        except discord.HTTPException as e:
            log.warning("Couldn't update Brawl Stars roles of %s: %s", member, e)
            problem = "I couldn't change your roles. Ask a Manager to check my permissions."
        nick = member.nick
        if todo.nick:
            above = member.id == guild.owner_id or member.top_role >= guild.me.top_role
            if above:
                problem = problem or f"I can't rename you because of your role, so set it yourself: `{todo.nick}`"
            elif reset or self._bad_nicks.get(member.id) != todo.nick:
                try:
                    await member.edit(nick=todo.nick, reason=reason)
                    nick = todo.nick
                    self._bad_nicks.pop(member.id, None)
                except discord.HTTPException as e:
                    log.warning("Couldn't set the nickname of %s: %s", member, e)
                    self._bad_nicks[member.id] = todo.nick
                    problem = problem or "Discord didn't accept your in-game name as a nickname."
        # Read them again: an account may have been unlinked in the meantime.
        accounts = self.of(member.id)
        main = main_account(accounts)
        if main and follows_game(nick, main.name):
            await self._save([replace(a, nick_name=main.name) for a in accounts])
        return Outcome(todo, problem)

    @commands.Cog.listener()
    async def on_clubs_refreshed(self) -> None:
        """Runs after every club check."""
        guild = self.bot.get_guild(TPCD_GUILD_ID)
        if not self.settings["sync"] or guild is None or self._sync_lock.locked():
            return
        async with self._sync_lock:
            try:
                await self._refresh_accounts()
                await self._sync_all(guild)
            except Exception:
                log.exception("Verification sync failed")

    async def _refresh_accounts(self) -> None:
        places = placements(self.clubs.snapshots())
        now, updated, look_up = time.time(), [], []
        for a in self.links.values():
            if profile := self.clubs.profiles.get(a.tag):
                a = with_profile(a, profile, now)
            if place := places.get(a.tag):
                a = with_placement(a, place)
            elif self.links[a.tag].club:
                # Gone from the member list. Ask the player's own profile before
                # taking a club role away.
                look_up.append(self.links[a.tag])
                continue
            updated.append(a)
        await self._save(updated)

        left = {a.tag for a in look_up}
        old = sorted((a for a in self.links.values() if a.tag not in left and now - a.checked_at > PROFILE_MAX_AGE),
                     key=lambda a: a.checked_at)
        api = self.clubs.api
        spare = ranked_budget(0, len(old), remaining=api.daily_remaining,
                              seconds_to_reset=(api.daily_reset or now) - now,
                              clubs=len(CLUB_TAGS), interval=REFRESH_MINUTES * 60)
        # At least one a cycle, or a busy day would leave them stale for good.
        for a in look_up + old[:min(PROFILES_PER_CYCLE, max(1, spare))]:
            try:
                fresh = with_profile(a, await api.player(a.tag), now)
            except ApiError as e:
                if e.status != 404:
                    log.warning("Verification: %s", e)
                    break
                fresh = replace(a, club="", position="", checked_at=now)  # the account is gone
            if self.links.get(a.tag) == a:  # not unlinked or updated while we waited
                await self._save([with_placement(fresh, place) if (place := places.get(a.tag)) else fresh])

    async def _sync_all(self, guild: discord.Guild) -> int:
        changed = 0
        for uid in {a.user_id for a in self.links.values()}:
            member = guild.get_member(uid)
            # Never act on an account whose profile was never read.
            if member is None or not all(a.checked_at for a in self.of(uid)):
                continue
            todo = plan((r.id for r in member.roles), member.nick, self.of(uid), joined=uid in self._joined)
            if todo.add or todo.remove or (todo.nick and self._bad_nicks.get(uid) != todo.nick
                                           and uid != guild.owner_id and member.top_role < guild.me.top_role):
                await self.sync_member(member)
                changed += 1
        if changed:
            log.info("Verification sync: %d members updated", changed)
        return changed

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Someone who verified before and came back gets everything back."""
        if self.settings["sync"] and member.guild.id == TPCD_GUILD_ID and self.of(member.id):
            await self.sync_member(member, reset=True)

    # -- linking ---------------------------------------------------------------

    async def _log(self, text: str, color: int = ACCENT) -> None:
        channel = self.bot.get_channel(VERIFY_LOG_CHANNEL)
        if channel is None:
            return
        try:
            await channel.send(view=card(text, color=color), allowed_mentions=NONE)
        except discord.HTTPException as e:
            log.warning("Couldn't post to the verify log: %s", e)

    def _proof_reason(self, account: Account, taken: bool) -> str | None:
        if taken:
            return "This account is linked to someone else right now, so I need to check it's yours."
        if account.club and account.position in ("president", "vicePresident"):
            return f"This account is a club {ROLE_LABELS[account.position].lower()}, so I need to check it's yours."
        if self.settings["proof"] == "always":
            return "I need to check this account is yours."
        return None

    async def start(self, interaction: discord.Interaction, raw: str) -> None:
        """From a typed tag to a linked account, or to the icon check."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            view = await self._start(interaction.user, raw)
        except Refused as e:
            view = card(str(e), color=RED)
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=NONE)

    def _room_for(self, user_id: int, tag: str) -> None:
        mine = self.of(user_id)
        if len(mine) >= MAX_ACCOUNTS and all(a.tag != tag for a in mine):
            raise Refused(f"You already have {MAX_ACCOUNTS} accounts linked. Unlink one first, under **My accounts**.")

    async def _start(self, member: discord.Member, raw: str) -> discord.ui.LayoutView:
        tag = parse_tag(raw)
        if tag is None:
            raise Refused("That isn't a player tag. It's under your name on your profile in the game, "
                          "and looks like `#ABC123XYZ`.")
        owner = self.links.get(tag)
        self._room_for(member.id, tag)
        profile = await self._member_profile(member, tag)
        account = self._fresh(Account(tag, member.id, linked_at=time.time()), profile)
        if owner and owner.user_id == member.id:
            return await self.finish(member, replace(account, source=owner.source, linked_at=owner.linked_at), profile)
        if reason := self._proof_reason(account, taken=owner is not None):
            now, pending = (profile.get("icon") or {}).get("id"), self._pending(member.id)
            if pending is None or pending["tag"] != tag:
                pending = {"tag": tag, "icon": pick_icon(now, profile.get("trophies") or 0)}
            elif now == pending["icon"]:  # typed the tag again after changing it
                return await self.finish(member, replace(account, source="proof"), profile, proven=True)
            pending |= {"name": account.name, "reason": reason, "until": time.time() + CHECK_TIME}
            await self._remember(member.id, pending)
            return self.proof_view(pending)
        return await self.finish(member, account, profile)

    # An icon check is remembered instead of living in its message: members leave
    # Discord to change the icon, and by the time they're back the app has often
    # dropped the message.

    def _pending(self, user_id: int) -> dict | None:
        check = self._checks.get(user_id)
        return check if check and check["until"] > time.time() else None

    async def _remember(self, user_id: int, check: dict | None) -> None:
        checks = {**self._checks, user_id: check}
        self._checks = {u: c for u, c in checks.items() if c and c["until"] > time.time()}
        await self.bot.db.kv_set(CHECKS_KEY, json.dumps(self._checks))

    async def open_verify(self, interaction: discord.Interaction) -> None:
        """Verify was pressed: carry on with an unfinished check, or ask for a tag."""
        if self._pending(interaction.user.id) is None:
            await interaction.response.send_modal(TagModal(self))
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(view=await self._check(interaction.user), ephemeral=True, allowed_mentions=NONE)

    async def press_check(self, interaction: discord.Interaction) -> None:
        if self._cooling(interaction.user.id):
            await interaction.response.send_message("Give it a few seconds before checking again.", ephemeral=True)
            return
        await interaction.response.defer()
        await interaction.edit_original_response(view=await self._check(interaction.user), allowed_mentions=NONE)

    def _cooling(self, user_id: int) -> bool:
        return time.monotonic() - self._last_check.get(user_id, -CHECK_COOLDOWN) < CHECK_COOLDOWN

    async def _check(self, member: discord.Member) -> discord.ui.LayoutView:
        """Linked if the icon is there now, otherwise the same step again."""
        pending = self._pending(member.id)
        if pending is None:
            return card("That check ran out. Press **Verify** again to get a new icon.", color=RED,
                        buttons=[PanelButton("verify")])
        if self._cooling(member.id):
            return self.proof_view(pending)
        self._last_check[member.id] = time.monotonic()
        try:
            self._room_for(member.id, pending["tag"])
            profile = await self._member_profile(member, pending["tag"])
            if (profile.get("icon") or {}).get("id") == pending["icon"]:
                account = Account(pending["tag"], member.id, source="proof", linked_at=time.time())
                return await self.finish(member, self._fresh(account, profile), profile, proven=True)
            note = ("Your icon hasn't changed yet. The game can take a minute or two to show it, "
                    "so wait a bit and check again.")
        except Refused as e:
            note = str(e)
        return self.proof_view(pending, note)

    @staticmethod
    def proof_view(check: dict, note: str = "") -> discord.ui.LayoutView:
        text = (f"### Is {_name(check['name'])} yours?\n{check['reason']}\n\n"
                f"1. In Brawl Stars, change your profile icon to this one: **{PROOF_ICONS[check['icon']][1]}**\n"
                "2. Come back here and press **Check**\n"
                "-# If this message is gone when you're back, just press **Verify** again. The icon stays the same "
                f"until <t:{int(check['until'])}:t>, and you can change it back once you're verified.")
        if note:
            text += f"\n\n⏳ {note}"
        return card(text, image=_icon_url(check["icon"]), timeout=VIEW_TIMEOUT,
                    buttons=[PanelButton("check"), PanelButton("other")])

    async def finish(self, member: discord.Member, account: Account, profile: dict, *,
                     proven: bool = False, by: discord.abc.User | None = None) -> discord.ui.LayoutView:
        """Save the link, hand out roles and say what changed."""
        before = self.links.get(account.tag)
        moved = before is not None and before.user_id != member.id
        if moved and not proven and by is None:
            raise Refused("Someone else linked this account a moment ago. Try again.")
        await self._save([account])
        if (check := self._checks.get(member.id)) and check["tag"] == account.tag:
            await self._remember(member.id, None)
        if moved and (previous := member.guild.get_member(before.user_id)):
            await self.sync_member(previous)
        outcome = await self.sync_member(member, reset=True)
        if before is None or moved:
            stats = [f"🏆 {account.trophies:,}", club_names(self.bot).get(account.club, "") if account.club else ""]
            how = f"by {by.mention}" if by else "checked with an icon" if proven else ""
            await self._log(f"{_link(account)} is now linked to {member.mention}\n-# "
                            + GAP.join(filter(None, [*stats, f"moved from <@{before.user_id}>" if moved else "", how])),
                            GREEN)
            self.bot.dispatch("account_linked", member, account)
        return self._result(member, account, outcome, (profile.get("icon") or {}).get("id"))

    def _result(self, member: discord.Member, account: Account, outcome: Outcome,
                icon: int | None = None) -> discord.ui.LayoutView:
        club = f"{GAP}{club_names(self.bot)[account.club]}" if account.club else ""
        lines = [f"### {_name(account.name)}", f"🏆 {account.trophies:,}{club}"]
        if outcome.plan.add:
            lines.append(f"**New roles:** {_roles(outcome.plan.add)}")
        if outcome.plan.remove:
            lines.append(f"**Removed:** {_roles(outcome.plan.remove)}")
        if outcome.plan.nick and not outcome.problem:
            lines.append(f"**Nickname:** {_name(outcome.plan.nick)}")
        if not outcome.plan:
            lines.append("Everything was already up to date.")
        if outcome.problem:
            lines.append(f"⚠️ {outcome.problem}")
        return card("\n".join(lines), image=_icon_url(icon), color=GREEN)

    async def unlink(self, guild: discord.Guild, account: Account, by: discord.abc.User) -> None:
        self.links.pop(account.tag, None)
        await self.bot.db.delete_account(account.tag)
        if member := guild.get_member(account.user_id):
            await self.sync_member(member)
        who = "" if by.id == account.user_id else f"{GAP}by {by.mention}"
        await self._log(f"{_link(account)} is no longer linked to <@{account.user_id}>\n-# `{account.tag}`{who}", RED)

    # -- what members use --------------------------------------------------------

    async def run_update(self, interaction: discord.Interaction, member: discord.Member) -> None:
        own = member.id == interaction.user.id
        accounts = self.of(member.id)
        if not accounts:
            who = "You haven't" if own else f"{member.mention} hasn't"
            await interaction.response.send_message(f"{who} linked a Brawl Stars account yet. "
                                                    "Use `/verify` to do that.", ephemeral=True, allowed_mentions=NONE)
            return
        now = time.monotonic()
        if now - self._last_update.get(member.id, -UPDATE_COOLDOWN) < UPDATE_COOLDOWN:
            await interaction.response.send_message("That was updated less than a minute ago.", ephemeral=True)
            return
        self._last_update[member.id] = now
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            icons = {}
            for a in accounts:
                profile = await self._profile(a.tag)
                icons[a.tag] = (profile.get("icon") or {}).get("id")
                if self.links.get(a.tag) == a:
                    await self._save([self._fresh(a, profile)])
            main = main_account(self.of(member.id))
            if main is None:
                raise Refused("That account was just unlinked.")
            view = self._result(member, main, await self.sync_member(member, reset=True), icons.get(main.tag))
        except Refused as e:
            view = card(str(e), color=RED)
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=NONE)

    def accounts_view(self, member: discord.abc.User, accounts: list[Account], *, own: bool) -> discord.ui.LayoutView:
        view = discord.ui.LayoutView(timeout=VIEW_TIMEOUT)
        box = discord.ui.Container(accent_color=ACCENT)
        box.add_item(discord.ui.TextDisplay("### Your accounts" if own else f"### Accounts of {member.mention}"))
        names = club_names(self.bot)
        for a in accounts:
            text = (f"{_link(a)}{GAP}`{a.tag}`\n"
                    f"-# {GAP.join(filter(None, [f'🏆 {a.trophies:,}', names.get(a.club, ''), f'linked <t:{int(a.linked_at)}:D>']))}")
            if not own:
                box.add_item(discord.ui.TextDisplay(text))
                continue

            async def remove(interaction: discord.Interaction, account: Account = a) -> None:
                await interaction.response.defer()
                if account.tag in {x.tag for x in self.of(member.id)}:
                    await self.unlink(interaction.guild, account, member)
                left = self.of(member.id)
                new = self.accounts_view(member, left, own=True) if left else card(
                    f"{_name(account.name)} is unlinked and its roles are gone.")
                await interaction.edit_original_response(view=new, allowed_mentions=NONE)

            box.add_item(discord.ui.Section(text, accessory=Click(remove, label="Unlink",
                                                                  style=discord.ButtonStyle.danger)))
        view.add_item(box)
        return view

    async def show_accounts(self, interaction: discord.Interaction) -> None:
        accounts = self.of(interaction.user.id)
        if not accounts:
            await interaction.response.send_message("You haven't linked a Brawl Stars account yet. "
                                                    "Use `/verify` to do that.", ephemeral=True)
            return
        await interaction.response.send_message(view=self.accounts_view(interaction.user, accounts, own=True),
                                                ephemeral=True, allowed_mentions=NONE)

    @app_commands.command(name="verify", description="Link your Brawl Stars account and get your roles")
    @app_commands.describe(tag="Your player tag, like #ABC123XYZ")
    @app_commands.guild_only()
    async def verify(self, interaction: discord.Interaction, tag: str | None = None) -> None:
        if tag is None:
            await self.open_verify(interaction)
        else:
            await self.start(interaction, tag)

    @app_commands.command(name="update", description="Update your Brawl Stars roles and nickname now")
    @app_commands.describe(member="Staff: update someone else")
    @app_commands.guild_only()
    async def update(self, interaction: discord.Interaction, member: discord.Member | None = None) -> None:
        if member and member.id != interaction.user.id and not is_staff(interaction):
            await interaction.response.send_message("You can only update yourself.", ephemeral=True)
            return
        await self.run_update(interaction, member or interaction.user)

    @app_commands.command(name="accounts", description="See or unlink your Brawl Stars accounts")
    @app_commands.guild_only()
    async def accounts(self, interaction: discord.Interaction) -> None:
        await self.show_accounts(interaction)

    @app_commands.command(name="find", description="See who a Brawl Stars account belongs to, or a member's accounts")
    @app_commands.describe(member="Show this member's accounts", tag="Show who has this player tag")
    @app_commands.guild_only()
    async def find(self, interaction: discord.Interaction, member: discord.Member | None = None,
                   tag: str | None = None) -> None:
        if member is None and tag is None:
            await interaction.response.send_message("Pick a member or enter a tag.", ephemeral=True)
            return
        if member is None:
            found = self.links.get(parse_tag(tag) or "")
            accounts = [found] if found else []
            missing = "Nobody here has linked that tag."
        else:
            accounts = self.of(member.id)
            missing = f"{member.mention} hasn't linked an account."
        if not accounts:
            await interaction.response.send_message(missing, ephemeral=True, allowed_mentions=NONE)
            return
        owner = member or interaction.guild.get_member(accounts[0].user_id) or discord.Object(accounts[0].user_id)
        if isinstance(owner, discord.Object):
            await interaction.response.send_message(
                f"That's {_link(accounts[0])}, linked to <@{owner.id}>, who left the server.",
                ephemeral=True, allowed_mentions=NONE, suppress_embeds=True)
            return
        await interaction.response.send_message(view=self.accounts_view(owner, accounts, own=False),
                                                ephemeral=True, allowed_mentions=NONE)

    # -- staff -----------------------------------------------------------------

    verification = app_commands.Group(name="verification", description="Manage Brawl Stars verification",
                                      guild_only=True)

    @verification.command(name="panel", description="Post the verification message with its buttons")
    @app_commands.describe(channel="Where to post it (default: here)")
    @staff_only()
    async def panel(self, interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
        channel = channel or interaction.channel
        try:
            await channel.send(view=PanelView(), allowed_mentions=NONE)
        except discord.HTTPException:
            await interaction.response.send_message(f"I can't post in {channel.mention}.", ephemeral=True)
            return
        await interaction.response.send_message(f"Posted in {channel.mention}.", ephemeral=True)

    @verification.command(name="link", description="Link an account to a member yourself, no check needed")
    @app_commands.describe(member="Who it belongs to", tag="Their player tag")
    @staff_only()
    async def link(self, interaction: discord.Interaction, member: discord.Member, tag: str) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if member.bot:
                raise Refused("Bots can't have a Brawl Stars account.")
            if (parsed := parse_tag(tag)) is None:
                raise Refused("That isn't a player tag. It looks like `#ABC123XYZ`.")
            profile = await self._profile(parsed)
            account = self._fresh(Account(parsed, member.id, source="staff", linked_at=time.time()), profile)
            view = await self.finish(member, account, profile, by=interaction.user)
        except Refused as e:
            view = card(str(e), color=RED)
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=NONE)

    @verification.command(name="unlink", description="Unlink a member's account and take its roles away")
    @app_commands.describe(tag="The player tag to unlink")
    @staff_only()
    async def unlink_command(self, interaction: discord.Interaction, tag: str) -> None:
        account = self.links.get(parse_tag(tag) or "")
        if account is None:
            await interaction.response.send_message("Nobody has linked that tag.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.unlink(interaction.guild, account, interaction.user)
        await interaction.followup.send(f"Unlinked **{_name(account.name)}** from <@{account.user_id}>.",
                                        ephemeral=True, allowed_mentions=NONE)

    @unlink_command.autocomplete("tag")
    async def _tags(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        out, current = [], current.lower()
        for a in self.links.values():
            member = interaction.guild.get_member(a.user_id)
            label = f"{clean_name(a.name)} {a.tag} ({member.display_name if member else 'left the server'})"
            if current in label.lower():
                out.append(app_commands.Choice(name=label[:100], value=a.tag))
        return out[:25]

    @verification.command(name="proof", description="Choose who has to prove an account is theirs")
    @app_commands.describe(who="Proving means switching to a given profile icon in the game")
    @app_commands.choices(who=[app_commands.Choice(name=n, value=v) for v, n in PROOF_MODES.items()])
    @staff_only()
    async def proof(self, interaction: discord.Interaction, who: app_commands.Choice[str]) -> None:
        await self._set(proof=who.value)
        await interaction.response.send_message({
            "always": "Everyone now has to switch their profile icon to link an account.",
            "auto": "A tag is enough now, except for accounts that are already linked to someone else or belong "
                    "to a club's president or vice president.",
        }[who.value], ephemeral=True)

    @verification.command(name="sync", description="Turn automatic role and nickname updates on or off")
    @app_commands.describe(on="On: roles follow the game after every club check")
    @staff_only()
    async def sync(self, interaction: discord.Interaction, on: bool) -> None:
        if on:
            await interaction.response.send_message(view=self.preview(interaction.guild), ephemeral=True,
                                                    allowed_mentions=NONE)
            return
        await self._set(sync=False)
        await interaction.response.send_message("Automatic updates are off. `/verify` and `/update` still work.",
                                                ephemeral=True)

    @verification.command(name="status", description="How many members are linked, and who still has to verify")
    @staff_only()
    async def status(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        here = {a.user_id for a in self.links.values() if guild.get_member(a.user_id)}
        lines = ["### Verification",
                 f"**{len(here)}** members linked{GAP}**{len(self.links)}** accounts in total",
                 f"Automatic updates are **{'on' if self.settings['sync'] else 'off'}**",
                 f"Proof needed: **{PROOF_MODES[self.settings['proof']].lower()}**"]
        if unlinked := self.unlinked(guild):
            lines.append(f"\n**{len(unlinked)} have the verified role but no linked account.** Their roles won't "
                         f"update until they verify again:\n{self._people(unlinked)}")
        await interaction.response.send_message(view=card("\n".join(lines)), ephemeral=True, allowed_mentions=NONE)

    # -- moving over from BrawlTools ---------------------------------------------

    @staticmethod
    def _log_text(message: discord.Message) -> str:
        """Everything a log message says. BrawlTools split it over title and description."""
        parts = [message.content]
        for e in message.embeds:
            parts += [e.title, e.description, *(f"{f.name}\n{f.value}" for f in e.fields)]
        return "\n".join(p for p in parts if p)

    def unlinked(self, guild: discord.Guild) -> list[discord.Member]:
        role = guild.get_role(VERIFIED_ROLE)
        linked = {a.user_id for a in self.links.values()}
        return [m for m in (role.members if role else []) if m.id not in linked and not m.bot]

    @staticmethod
    def _people(members: list, limit: int = 30) -> str:
        rest = f" and {len(members) - limit} more" if len(members) > limit else ""
        # Names, not mentions: Discord shows those as @unknown-user for anyone the reader hasn't seen lately.
        return ", ".join(discord.utils.escape_markdown(m.display_name) for m in members[:limit]) + rest

    def preview(self, guild: discord.Guild) -> discord.ui.LayoutView:
        """What turning automatic updates on would change, before it does."""
        clubs, places = set(CLUB_ROLES.values()), placements(self.clubs.snapshots())
        gain, lose, other, nicks = [], [], 0, 0

        def now(a: Account) -> Account:
            # Stored data can be old while updates are off, the club lists aren't.
            place = places.get(a.tag)
            return with_placement(a, place) if place else replace(a, club="", position="")

        for uid in {a.user_id for a in self.links.values()}:
            member, accounts = guild.get_member(uid), [now(a) for a in self.of(uid)]
            if member is None or not all(a.checked_at for a in accounts):
                continue
            todo = plan((r.id for r in member.roles), member.nick, accounts)
            if todo.add & clubs:
                gain.append(member)
            if todo.remove & clubs:
                lose.append(member)
            other += bool((todo.add | todo.remove) - clubs)
            nicks += bool(todo.nick)
        lines = ["### Turn on automatic updates?",
                 "Roles and nicknames will follow the game after every club check. To catch up, the first one will:"]
        if gain:
            lines.append(f"- give **{len(gain)}** members a club role: {self._people(gain)}")
        if lose:
            lines.append(f"- take a club role from **{len(lose)}** who left that club: {self._people(lose)}")
        if other:
            lines.append(f"- change the trophy, ranked or position role of **{other}** members")
        if nicks:
            lines.append(f"- fix **{nicks}** nicknames")
        if not (gain or lose or other or nicks):
            lines[1] = "Roles and nicknames will follow the game after every club check. Everything matches already."
        lines.append("-# Members who haven't linked an account aren't touched.")

        async def turn_on(interaction: discord.Interaction) -> None:
            await self._set(sync=True)
            await interaction.response.edit_message(view=card(
                "Automatic updates are on. The first round starts now and takes a few minutes.", color=GREEN))
            await self.on_clubs_refreshed()

        return card("\n".join(lines), timeout=VIEW_TIMEOUT,
                    buttons=[Click(turn_on, label="Turn on", style=discord.ButtonStyle.success)])

    @verification.command(name="import", description="Bring over everyone who verified with BrawlTools")
    @staff_only()
    async def import_(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild, channel = interaction.guild, interaction.guild.get_channel(VERIFY_LOG_CHANNEL)
        entries = []
        try:
            async for m in channel.history(limit=None, oldest_first=True):
                if m.author.id == BRAWLTOOLS_BOT_ID:  # nobody else gets to write links
                    entries.append((self._log_text(m), m.created_at.timestamp()))
        except (discord.HTTPException, AttributeError):
            await interaction.followup.send("I can't read the verify log channel, so nothing was imported.",
                                            ephemeral=True)
            return
        found = read_verify_log(entries)
        if not found:
            await interaction.followup.send(f"I read {len(entries)} BrawlTools messages in {channel.mention} but found "
                                            "no linked accounts in them, so nothing was imported.", ephemeral=True)
            return
        todo = []
        for tag, (uid, name, at) in found.items():
            member = guild.get_member(uid)
            if tag not in self.links and member and member.get_role(VERIFIED_ROLE):
                todo.append(Account(tag, uid, name=name, nick_name=name, source="brawltools", linked_at=at))
        if todo:
            await interaction.edit_original_response(view=card(
                f"Found {len(todo)} accounts. Reading their profiles, this takes a minute or two."))
        done = gone = failed = 0
        for account in todo:
            try:
                profile = await self.clubs.api.player(account.tag)
            except ApiError as e:
                gone += e.status == 404
                failed += e.status != 404
                if e.status == 429:
                    failed += len(todo) - done - gone - failed
                    break
                continue
            if account.tag not in self.links:  # they may have verified while this was running
                await self._save([self._fresh(account, profile)])
            done += 1
        log.info("Imported %d BrawlTools accounts (%d gone, %d failed)", done, gone, failed)
        lines = [f"### Imported {done} accounts from BrawlTools", "Nobody's roles or nickname changed yet."]
        if gone:
            lines.append(f"{gone} of the old accounts don't exist anymore.")
        if failed:
            lines.append(f"{failed} couldn't be read right now. Run this again later to get them.")
        if unlinked := self.unlinked(guild):
            lines.append(f"**{len(unlinked)} members have to verify again**, they weren't in the log: "
                         f"{self._people(unlinked)}")
        await interaction.edit_original_response(view=card("\n".join(lines), color=GREEN),
                                                 allowed_mentions=NONE)
        if not self.settings["sync"]:
            await interaction.followup.send(view=self.preview(guild), ephemeral=True, allowed_mentions=NONE)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Verification(bot))
