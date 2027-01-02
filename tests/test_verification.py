from __future__ import annotations

import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from bot import accounts as ac
from bot.accounts import Account
from bot.brawltools import ApiError
from bot.clubs import CLUB_TAGS
from bot.cogs import verification as mod
from bot.cogs.verification import PanelButton, PanelView, Refused, Verification
from bot.db import Database
from bot.levels import TPCD_GUILD_ID

C1, C2 = CLUB_TAGS[0], CLUB_TAGS[1]
R1, R2 = ac.CLUB_ROLES[C1], ac.CLUB_ROLES[C2]


def acc(tag: str = "#2PP", user: int = 1, **kw) -> Account:
    return Account(**{"tag": tag, "user_id": user, "name": "swat", "trophies": 45_000, "ranked": 16,
                      "checked_at": 1.0, "linked_at": 1.0, **kw})


def profile(name: str = "swat", trophies: int = 45_000, ranked: int = 5, highest: int = 16, club: str = "",
            icon: int = 28000099) -> dict:
    return {"name": name, "trophies": trophies, "ranked": ranked, "highestRanked": highest, "icon": {"id": icon},
            "club": {"tag": f"#{club}", "name": "x"} if club else {}}


class RuleTests(unittest.TestCase):
    def test_tags(self) -> None:
        for text in ("2pp0llqgo", " #2PP0LLQG0 ", "https://brawltools.net/player/2PP0LLQG0/", "%232PP0LLQG0"):
            self.assertEqual(ac.parse_tag(text), "#2PP0LLQG0")
        for text in ("", "#", "swat", "#ABC123", "<@123>", "2" * 20):
            self.assertIsNone(ac.parse_tag(text))

    def test_roles_for_a_club_member(self) -> None:
        roles = ac.wanted_roles([acc(club=C2, position="senior")])
        self.assertEqual(roles, {ac.VERIFIED_ROLE, R2, ac.POSITION_ROLES["senior"], ac.TROPHY_ROLES[40_000],
                                 ac.RANKED_ROLES["legendary"]})

    def test_trophy_thresholds(self) -> None:
        def got(trophies: int) -> set[int]:
            return ac.wanted_roles([acc(trophies=trophies, ranked=None)]) - {ac.VERIFIED_ROLE}

        self.assertEqual(got(999), set())
        self.assertEqual(got(1_000), {ac.TROPHY_ROLES[1_000]})
        self.assertEqual(got(119_999), {ac.TROPHY_ROLES[100_000]})
        self.assertEqual(got(120_000), {ac.TROPHY_ROLES[120_000]})
        self.assertEqual(got(999_999), {ac.TROPHY_ROLES[200_000]})

    def test_ranked_follows_the_best_rank_ever(self) -> None:
        a = ac.with_profile(acc(ranked=None), profile(ranked=4, highest=19), 5)
        self.assertEqual(a.ranked, 19)
        self.assertIn(ac.RANKED_ROLES["masters"], ac.wanted_roles([a]))
        never = ac.with_profile(acc(), profile(ranked=0, highest=0), 5)
        self.assertFalse(ac.wanted_roles([never]) & set(ac.RANKED_ROLES.values()))

    def test_two_accounts_add_up(self) -> None:
        both = [acc("#2PP", club=C1, position="member", trophies=30_000),
                acc("#2YY", club=C2, position="vicePresident", trophies=80_000, ranked=22)]
        self.assertEqual(ac.wanted_roles(both), {
            ac.VERIFIED_ROLE, R1, R2, ac.POSITION_ROLES["vicePresident"], ac.TROPHY_ROLES[80_000],
            ac.RANKED_ROLES["pro"]})

    def test_plan_only_touches_its_own_roles(self) -> None:
        other = 123
        todo = ac.plan({other, R1, ac.UNVERIFIED_ROLE, ac.TROPHY_ROLES[30_000]}, "swat", [acc()])
        self.assertEqual(todo.remove, {R1, ac.UNVERIFIED_ROLE, ac.TROPHY_ROLES[30_000]})
        self.assertIn(ac.VERIFIED_ROLE, todo.add)
        self.assertFalse(ac.plan(ac.wanted_roles([acc()]), "swat", [acc()]))  # nothing to do

    def test_nicknames(self) -> None:
        club, none = [acc(club=C2, nick_name="swat")], [acc(nick_name="swat")]
        nick = ac.wanted_nick
        self.assertEqual(nick("swat", club), "TPCD² | swat")
        self.assertIsNone(nick("TPCD² | swat", club))
        self.assertEqual(nick("TPCD¹ | swat", club), "TPCD² | swat")  # moved clubs
        self.assertEqual(nick("TPCD² |swat", none), "swat")  # left, odd spacing
        self.assertEqual(nick("TPCD¹ | My Own Name", club), "TPCD² | My Own Name")  # their own name stays
        self.assertIsNone(nick("PNX | Raze", none))
        self.assertIsNone(nick("Raze", club))  # in a club, chose to have no prefix
        self.assertEqual(nick("Raze", club, joined=True), "TPCD² | Raze")
        self.assertIsNone(nick("Unc Who Grinds For A Living", club, joined=True))  # wouldn't fit
        self.assertEqual(nick("PNX | Raze", none, reset=True), "swat")  # asked for with /update
        self.assertIsNone(nick(None, none))  # cleared on purpose
        self.assertEqual(nick(None, club), "TPCD² | swat")

    def test_nickname_follows_a_rename_in_the_game(self) -> None:
        renamed = [acc(name="<c3>new name</c>", nick_name="<c3>old name</c>", club=C1)]
        self.assertEqual(ac.wanted_nick("TPCD¹ | <c3>old name</c>", renamed), "TPCD¹ | new name")
        self.assertEqual(ac.wanted_nick("TPCD¹ | old name", renamed), "TPCD¹ | new name")
        self.assertTrue(ac.follows_game("TPCD¹ | new name", "<c3>new name</c>"))
        self.assertFalse(ac.follows_game("someone", "new name"))

    def test_nickname_edge_cases(self) -> None:
        long = ac.wanted_nick(None, [acc(name="🐇" * 20, club=C1)])
        self.assertLessEqual(len(long.encode("utf-16-le")) // 2, 32)
        self.assertEqual(ac.wanted_nick(None, [acc(name="TPCD | Clout", club=C2)]), "TPCD² | TPCD | Clout")
        self.assertEqual(ac.wanted_nick("TPCD² | swat", []), "swat")  # unlinked: just the prefix goes
        self.assertIsNone(ac.wanted_nick("swat", []))
        self.assertIsNone(ac.wanted_nick(None, []))

    def test_placements_prefer_the_newest_check(self) -> None:
        member = {"tag": "#2PP", "name": "swat", "role": "senior", "trophies": 5}
        clubs = {C1: ({"members": [member]}, 200.0), C2: ({"members": [{**member, "role": "member"}]}, 100.0)}
        self.assertEqual(ac.placements(clubs)["#2PP"], ac.Placement(C1, "senior", "swat", 5))

    def test_profile_keeps_a_known_position_only_in_the_same_club(self) -> None:
        a = acc(club=C1, position="senior")
        self.assertEqual(ac.with_profile(a, profile(club=C1), 2).position, "senior")
        self.assertEqual(ac.with_profile(a, profile(club=C2), 2).position, "member")
        gone = ac.with_profile(a, profile(club="ZZZ"), 2)  # someone else's club
        self.assertEqual((gone.club, gone.position), ("", ""))

    def test_proof_icon_is_owned_and_different(self) -> None:
        for _ in range(60):
            self.assertIn(ac.pick_icon(28000000, 50), {28000003})
            self.assertNotEqual(ac.pick_icon(28000020, 90_000), 28000020)

    def test_reading_the_brawltools_log(self) -> None:
        def done(user: int, tag: str, name: str = "x") -> str:
            return ("Verification completed.\nSuccessfully linked the Brawl Stars account "
                    f"[{name}](https://api.brawltools.net/url/p/{tag}) to <@!{user}>'s Discord account.")

        def lost(user: int, tag: str) -> str:
            return ("## <:no:1> Member synchronization failed.\r\n<:tag:1> [x](https://api.brawltools.net/url/p/"
                    f"{tag})\r\n<:discord:1> <@{user}>\r\nMember not found.")

        old = "## <:no:1> Member synchronization failed.\r\n x [#2YY](https://brawltime.ninja/profile/2YY)\r\n <@9>"
        links = ac.read_verify_log([
            (done(1, "2PP", "first"), 1), (done(2, "2PP", "moved"), 2), (lost(1, "2PP"), 3),  # 1 lost it already
            (done(3, "2LL"), 4), (lost(3, "2LL"), 5),  # left for good
            (done(4, "2GG"), 6), (lost(4, "2GG"), 7), (done(4, "2GG", "back"), 8),
            (old, 9), ("## Sync completed. Successfully synced Members: 184/184", 10),
        ])
        self.assertEqual(links, {"#2PP": (2, "moved", 2), "#2GG": (4, "back", 8)})


class FakeRole(SimpleNamespace):
    pass


class FakeMember:
    def __init__(self, uid: int, guild, roles=(), nick=None, top=1) -> None:
        self.id, self.guild, self.nick, self.bot = uid, guild, nick, False
        self.role_ids, self.top_role, self.mention = set(roles), top, f"<@{uid}>"
        self.display_name = nick or f"user{uid}"
        guild.people[uid] = self

    roles = property(lambda self: [FakeRole(id=i) for i in self.role_ids])

    def get_role(self, rid):
        return rid in self.role_ids or None

    async def add_roles(self, *roles, reason=None):
        self.role_ids |= {r.id for r in roles}

    async def remove_roles(self, *roles, reason=None):
        self.role_ids -= {r.id for r in roles}

    async def edit(self, *, nick, reason=None):
        self.nick = nick


class FakeGuild:
    id, owner_id = TPCD_GUILD_ID, 999

    def __init__(self) -> None:
        self.people: dict[int, FakeMember] = {}
        self.me = SimpleNamespace(top_role=50)
        self.log = SimpleNamespace(send=mock.AsyncMock())

    get_member = lambda self, uid: self.people.get(uid)  # noqa: E731

    def get_role(self, rid):
        return FakeRole(id=rid, members=[m for m in self.people.values() if rid in m.role_ids])

    def get_channel(self, cid):
        return self.log if cid == ac.VERIFY_LOG_CHANNEL else None


class FakeApi:
    daily_remaining, daily_reset = 2000, None

    def __init__(self) -> None:
        self.players: dict[str, dict | int] = {}
        self.calls: list[str] = []
        self.during = None

    async def player(self, tag: str) -> dict:
        self.calls.append(tag)
        if self.during:
            await self.during()
        got = self.players.get(tag, 404)
        if isinstance(got, int):
            raise ApiError(f"HTTP {got}", got)
        return got


def text_of(view) -> str:
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


def button(view, label: str):
    found = [i for i in view.walk_children() if isinstance(i, (discord.ui.Button, PanelButton))
             and getattr(i, "item", i).label == label]
    assert found, f"no {label} button"
    return found[0]


class CogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.dir.name) / "bot.db")
        await self.db.connect()
        self.guild, self.api, self.snaps = FakeGuild(), FakeApi(), {}
        clubs = SimpleNamespace(api=self.api, profiles={}, snapshots=lambda: self.snaps,
                                summaries=lambda: [SimpleNamespace(tag=C1, name="TPCD"), SimpleNamespace(tag=C2, name="TPCD²")])
        self.clubs = clubs
        self.bot = SimpleNamespace(
            db=self.db, get_cog=lambda name: {"ClubOverview": clubs, "Verification": self.cog}.get(name),
            get_guild=lambda gid: self.guild, get_channel=self.guild.get_channel,
            add_dynamic_items=lambda *a: None, dispatch=mock.Mock(),
        )
        self.cog = Verification(self.bot)
        await self.cog.cog_load()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.dir.cleanup()

    def in_club(self, club: str, *tags: str, role: str = "member", trophies: int = 45_000, name: str = "swat") -> None:
        members = [{"tag": t, "name": name, "role": role, "trophies": trophies} for t in tags]
        self.snaps[club] = ({"name": "x", "members": members}, time.time())

    def interaction(self, member):
        return SimpleNamespace(
            user=member, guild=self.guild, client=self.bot,
            response=SimpleNamespace(defer=mock.AsyncMock(), send_message=mock.AsyncMock(),
                                     edit_message=mock.AsyncMock(), send_modal=mock.AsyncMock()),
            followup=SimpleNamespace(send=mock.AsyncMock()), edit_original_response=mock.AsyncMock(),
        )

    async def verify(self, member, tag: str = "2PP"):
        i = self.interaction(member)
        await self.cog.start(i, tag)
        return i.followup.send.await_args.kwargs["view"]

    async def test_verify_links_and_survives_a_restart(self) -> None:
        m = FakeMember(1, self.guild, roles=[ac.UNVERIFIED_ROLE, 77])
        self.api.players["#2PP"] = profile(club=C1)
        self.in_club(C1, "#2PP", role="senior")
        text = text_of(await self.verify(m))
        self.assertIn("**New roles:**", text)
        self.assertEqual(m.role_ids, {77, ac.VERIFIED_ROLE, R1, ac.POSITION_ROLES["senior"],
                                      ac.TROPHY_ROLES[40_000], ac.RANKED_ROLES["legendary"]})
        self.assertEqual(m.nick, "TPCD¹ | swat")
        self.assertIn("is now linked to <@1>", text_of(self.guild.log.send.await_args.kwargs["view"]))
        self.assertFalse(self.guild.log.send.await_args.kwargs["allowed_mentions"].users)
        again = Verification(self.bot)
        await again.cog_load()
        self.assertEqual(again.links, self.cog.links)
        self.assertEqual(again.links["#2PP"].nick_name, "swat")

    async def test_bad_tags_and_api_trouble_change_nothing(self) -> None:
        m = FakeMember(1, self.guild)
        self.assertIn("isn't a player tag", text_of(await self.verify(m, "swat")))
        self.assertIn("No player has the tag", text_of(await self.verify(m, "2PP")))
        self.api.players["#2PP"] = 503
        self.assertIn("isn't available right now", text_of(await self.verify(m)))
        self.assertEqual((self.cog.links, m.role_ids, m.nick), ({}, set(), None))

    async def test_taken_account_needs_the_icon_and_then_moves(self) -> None:
        old, new = FakeMember(1, self.guild), FakeMember(2, self.guild)
        self.api.players["#2PP"] = profile()
        await self.verify(old)
        with mock.patch.object(mod, "pick_icon", return_value=28000020):
            view = await self.verify(new)
        self.assertIn("linked to someone else", text_of(view))
        self.assertEqual(self.cog.links["#2PP"].user_id, 1)

        i = self.interaction(new)
        await button(view, "Check").callback(i)
        shown = i.edit_original_response.await_args.kwargs["view"]
        self.assertIn("hasn't changed yet", text_of(shown))
        self.assertEqual(self.cog.links["#2PP"].user_id, 1)

        await button(shown, "Check").callback(i)  # straight away again
        self.assertIn("few seconds", i.response.send_message.await_args.args[0])

        self.cog._last_check.clear()
        self.api.players["#2PP"] = profile(icon=28000020)
        await button(shown, "Check").callback(i)
        self.assertEqual((self.cog.links["#2PP"].user_id, self.cog.links["#2PP"].source), (2, "proof"))
        self.assertIn(ac.VERIFIED_ROLE, new.role_ids)
        self.assertEqual(old.role_ids, set())
        self.assertIn("moved from <@1>", text_of(self.guild.log.send.await_args.kwargs["view"]))

    async def start_check(self, member) -> int:
        """Ask for an account that needs proof; the icon it wants."""
        self.api.players["#2PP"] = profile(club=C1)
        self.in_club(C1, "#2PP", role="president")
        self.assertIn("is a club president", text_of(await self.verify(member)))
        return self.cog._checks[member.id]["icon"]

    async def test_check_survives_losing_the_message(self) -> None:
        m = FakeMember(1, self.guild)
        icon = await self.start_check(m)
        for _ in range(5):  # starting over keeps asking for the same icon
            await self.verify(m)
            self.assertEqual(self.cog._checks[1]["icon"], icon)

        i = self.interaction(m)  # Verify on the panel, before changing it
        await PanelButton("verify").callback(i)
        i.response.send_modal.assert_not_awaited()
        self.assertIn("hasn't changed yet", text_of(i.followup.send.await_args.kwargs["view"]))
        self.assertEqual(self.cog.links, {})

        again = Verification(self.bot)  # a restart in between
        await again.cog_load()
        self.cog = again
        self.api.players["#2PP"] = profile(club=C1, icon=icon)
        i = self.interaction(m)
        await PanelButton("verify").callback(i)
        self.assertIn("New roles", text_of(i.followup.send.await_args.kwargs["view"]))
        self.assertEqual((again.links["#2PP"].user_id, again.links["#2PP"].source), (1, "proof"))
        self.assertEqual((again._checks, await self.db.kv_get(mod.CHECKS_KEY)), ({}, "{}"))

        i = self.interaction(m)  # done, so Verify asks for a tag again
        await PanelButton("verify").callback(i)
        i.response.send_modal.assert_awaited_once()

    async def test_typing_the_tag_again_finishes_the_check(self) -> None:
        m = FakeMember(1, self.guild)
        self.api.players["#2PP"] = profile(club=C1, icon=await self.start_check(m))
        self.assertIn("New roles", text_of(await self.verify(m)))
        self.assertEqual(self.cog.links["#2PP"].source, "proof")

    async def test_check_belongs_to_one_member_and_runs_out(self) -> None:
        m, other = FakeMember(1, self.guild), FakeMember(2, self.guild)
        icon = await self.start_check(m)
        self.api.players["#2PP"] = profile(club=C1, icon=icon)
        self.assertIn("press **Check**", text_of(await self.verify(other)))  # m's icon doesn't count for them
        self.assertNotEqual(self.cog._checks[2]["icon"], icon)
        self.assertEqual(self.cog.links, {})
        self.cog._checks[1]["until"] = time.time() - 1
        i = self.interaction(m)
        await PanelButton("check").callback(i)
        self.assertIn("ran out", text_of(i.edit_original_response.await_args.kwargs["view"]))
        self.assertEqual(self.cog.links, {})

    async def test_leaders_and_strict_mode_need_proof(self) -> None:
        m = FakeMember(1, self.guild)
        self.api.players["#2PP"] = profile(club=C1)
        self.in_club(C1, "#2PP", role="president")
        self.assertIn("is a club president", text_of(await self.verify(m)))
        self.in_club(C1, "#2PP", role="member")
        await self.cog._set(proof="always")
        self.assertIn("check this account is yours", text_of(await self.verify(m)))
        self.assertEqual(self.cog.links, {})

    async def test_someone_linking_it_first_is_not_overwritten(self) -> None:
        a, b = FakeMember(1, self.guild), FakeMember(2, self.guild)
        await self.cog.finish(a, acc(user=1), profile())
        with self.assertRaises(Refused):
            await self.cog.finish(b, acc(user=2), profile())
        self.assertEqual(self.cog.links["#2PP"].user_id, 1)

    async def test_limits(self) -> None:
        m = FakeMember(1, self.guild)
        for tag in ("#2PP", "#2YY", "#2LL", "#2QQ"):
            self.api.players[tag] = profile()
        for tag in ("2PP", "2YY", "2LL"):
            await self.verify(m, tag)
        self.assertIn("already have 3 accounts", text_of(await self.verify(m, "2QQ")))
        for _ in range(20):
            await self.verify(m, "2PP")
        self.assertEqual(len(self.api.calls), mod.LOOKUPS)
        self.assertIn("a lot of tries", text_of(await self.verify(m, "2PP")))

    async def test_nickname_it_may_not_change(self) -> None:
        m = FakeMember(1, self.guild, top=50)
        self.api.players["#2PP"] = profile()
        self.assertIn("set it yourself: `swat`", text_of(await self.verify(m)))
        self.assertIsNone(m.nick)
        self.assertIn(ac.VERIFIED_ROLE, m.role_ids)

    async def test_sync_is_off_until_turned_on_and_skips_unlinked(self) -> None:
        linked = FakeMember(1, self.guild, roles=[ac.VERIFIED_ROLE, R2], nick="TPCD² | swat")
        stranger = FakeMember(2, self.guild, roles=[ac.VERIFIED_ROLE, R2, ac.TROPHY_ROLES[1_000]], nick="TPCD² | x")
        await self.cog._save([acc(nick_name="swat", checked_at=time.time())])
        self.in_club(C1, "#2PP")
        await self.cog.on_clubs_refreshed()
        self.assertIn(R2, linked.role_ids)

        view = self.cog.preview(self.guild)
        self.assertIn("give **1** members a club role: TPCD² \\| swat", text_of(view))
        self.assertIn("take a club role from **1**", text_of(view))
        await button(view, "Turn on").callback(self.interaction(linked))
        self.assertTrue(self.cog.settings["sync"])
        self.assertIn(R1, linked.role_ids)
        self.assertNotIn(R2, linked.role_ids)
        self.assertEqual(linked.nick, "TPCD¹ | swat")
        self.assertEqual((stranger.role_ids, stranger.nick),
                         ({ac.VERIFIED_ROLE, R2, ac.TROPHY_ROLES[1_000]}, "TPCD² | x"))
        self.assertEqual([m.id for m in self.cog.unlinked(self.guild)], [2])

    async def test_club_role_only_goes_once_the_profile_agrees(self) -> None:
        m = FakeMember(1, self.guild, roles=ac.wanted_roles([acc(club=C1, position="member")]), nick="TPCD¹ | swat")
        await self.cog._save([acc(club=C1, position="member", nick_name="swat", checked_at=time.time())])
        await self.cog._set(sync=True)
        self.snaps[C1] = ({"name": "x", "members": []}, time.time())
        for answer in (503, profile(club=C1)):  # API down, or it still says they're in
            self.api.players["#2PP"] = answer
            await self.cog.on_clubs_refreshed()
            self.assertIn(R1, m.role_ids)
        self.api.players["#2PP"] = profile()
        await self.cog.on_clubs_refreshed()
        self.assertNotIn(R1, m.role_ids)
        self.assertEqual(m.nick, "swat")
        self.assertIn(ac.VERIFIED_ROLE, m.role_ids)

    async def test_joining_a_club_adds_the_prefix_to_a_custom_name_once(self) -> None:
        m = FakeMember(1, self.guild, nick="Raze")
        await self.cog._save([acc(checked_at=time.time())])
        await self.cog._set(sync=True)
        self.in_club(C2, "#2PP")
        await self.cog.on_clubs_refreshed()
        self.assertEqual(m.nick, "TPCD² | Raze")
        m.nick = "Raze"  # they take it off again
        await self.cog.on_clubs_refreshed()
        self.assertEqual(m.nick, "Raze")

    async def test_unlinking_during_a_lookup_sticks(self) -> None:
        FakeMember(1, self.guild)
        await self.cog._save([acc(checked_at=1.0)])
        await self.cog._set(sync=True)
        self.api.players["#2PP"] = profile()

        async def unlink() -> None:
            self.api.during = None
            await self.cog.unlink(self.guild, self.cog.links["#2PP"], SimpleNamespace(id=1, mention="<@1>"))

        self.api.during = unlink
        await self.cog.on_clubs_refreshed()
        self.assertEqual((self.cog.links, await self.db.accounts()), ({}, []))

    async def test_profiles_from_the_ranked_refresh_are_reused(self) -> None:
        await self.cog._save([acc(checked_at=1.0)])
        self.in_club(C1, "#2PP", trophies=70_000)
        self.clubs.profiles["#2PP"] = profile(highest=20, club=C1)
        await self.cog._refresh_accounts()
        self.assertEqual(self.api.calls, [])
        a = self.cog.links["#2PP"]
        self.assertEqual((a.club, a.trophies, a.ranked), (C1, 70_000, 20))

    async def test_unlink_takes_the_roles_away(self) -> None:
        m = FakeMember(1, self.guild, roles=[77])
        self.api.players["#2PP"] = profile(club=C1)
        self.in_club(C1, "#2PP")
        await self.verify(m)
        view = self.cog.accounts_view(m, self.cog.of(1), own=True)
        await button(view, "Unlink").callback(self.interaction(m))
        self.assertEqual((m.role_ids, m.nick, await self.db.accounts()), ({77}, "swat", []))
        self.assertFalse([i for i in self.cog.accounts_view(m, [acc()], own=False).walk_children()
                          if isinstance(i, discord.ui.Button)])

    async def test_import(self) -> None:
        FakeMember(1, self.guild, roles=[ac.VERIFIED_ROLE], nick="old name")
        FakeMember(2, self.guild, roles=[ac.VERIFIED_ROLE])  # not in the log
        FakeMember(3, self.guild)  # in the log, but no longer verified
        FakeMember(4, self.guild, roles=[ac.VERIFIED_ROLE])  # account deleted
        line = "Successfully linked the Brawl Stars account [old name](https://x/p/{}) to <@!{}>'s Discord account."

        def msg(uid: int, tag: str, author: int = ac.BRAWLTOOLS_BOT_ID):
            return SimpleNamespace(author=SimpleNamespace(id=author), content="", created_at=discord.utils.utcnow(),
                                   embeds=[discord.Embed(title="Verification completed.",  # how BrawlTools sent it
                                                         description=line.format(tag, uid))])

        async def history(**_):
            for m in (msg(1, "2PP"), msg(3, "2LL"), msg(4, "2GG"), msg(2, "2QQ", author=5)):  # the last is a fake
                yield m

        self.guild.log.history = history
        self.api.players.update({"#2PP": profile("new name"), "#2LL": profile(), "#2QQ": profile()})
        i = self.interaction(self.guild.people[2])
        with mock.patch.object(FakeMember, "get_role", lambda self, r: r in self.role_ids or None):
            await Verification.import_.callback(self.cog, i)
        self.assertEqual(list(self.cog.links), ["#2PP"])
        text = text_of(i.edit_original_response.await_args.kwargs["view"])
        self.assertIn("Imported 1 accounts", text)
        self.assertIn("1 of the old accounts don't exist", text)
        self.assertIn("**2 members have to verify again**", text)
        self.assertEqual(self.guild.people[1].nick, "old name")  # nothing changed yet
        self.assertIn("fix **1** nicknames", text_of(i.followup.send.await_args.kwargs["view"]))
        self.assertIn("in the log: user2, user4", text)

    async def test_import_says_so_when_the_log_has_no_links(self) -> None:
        FakeMember(1, self.guild, roles=[ac.VERIFIED_ROLE])

        async def history(**_):
            yield SimpleNamespace(author=SimpleNamespace(id=ac.BRAWLTOOLS_BOT_ID), content="",
                                  created_at=discord.utils.utcnow(), embeds=[discord.Embed(title="Sync completed.")])

        self.guild.log.history, self.guild.log.mention = history, "#verify-log"
        i = self.interaction(self.guild.people[1])
        await Verification.import_.callback(self.cog, i)
        self.assertIn("I read 1 BrawlTools messages", i.followup.send.await_args.args[0])
        i.edit_original_response.assert_not_awaited()


class PanelTests(unittest.IsolatedAsyncioTestCase):
    async def test_panel_buttons_work_after_a_restart(self) -> None:
        items = [i for i in PanelView().walk_children() if isinstance(i, PanelButton)]
        self.assertEqual([i.action for i in items], ["verify", "accounts", "update"])
        for i in items:
            match = PanelButton.__discord_ui_compiled_template__.fullmatch(i.item.custom_id)
            self.assertEqual((await PanelButton.from_custom_id(None, None, match)).action, i.action)
        check = {"tag": "#2PP", "name": "swat", "icon": 28000020, "reason": "x", "until": 1.0}
        on_check = [i for i in Verification.proof_view(check).walk_children() if isinstance(i, PanelButton)]
        self.assertEqual([i.action for i in on_check], ["check", "other"])

    async def test_modal_payload(self) -> None:
        data = mod.TagModal(None).to_dict()
        self.assertLessEqual(len(data["components"][0]["label"]), 45)
        self.assertLessEqual(len(data["components"][0]["description"]), 100)


if __name__ == "__main__":
    unittest.main()
