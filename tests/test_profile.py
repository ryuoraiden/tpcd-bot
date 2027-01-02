from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord
from PIL import Image

from bot import profile as pr
from bot.accounts import Account
from bot.brawltools import ApiError, BrawlToolsClient
from bot.clubs import CLUB_TAGS, period_start, report_day
from bot.cogs import profile as mod
from bot.cogs.profile import AccountMenu, PageMenu, Profile
from bot.config import config
from bot.db import Database
from bot.profile import Gains, near_prestige, read_battles, read_stats, season_gains, season_label, sum_up
from bot.profile_card import render_profile_card, render_season_chart

TAG, NOW = "#2PP", 1798870038
GAME = [
    {"id": 1, "starPowers": [1, 2], "gadgets": [1, 2], "gearCount": 6, "locked": False, "buffies": [1, 2, 3]},
    {"id": 2, "starPowers": [1, 2], "gadgets": [1, 2], "gearCount": 7, "locked": False, "buffies": []},
    {"id": 3, "starPowers": [1, 2], "gadgets": [1, 2], "gearCount": 6, "locked": False, "buffies": []},
    {"id": 4, "starPowers": [], "gadgets": [], "gearCount": 6, "locked": True, "buffies": []},
]


def brawler(i: int, name: str, trophies: int, best: int | None = None, **kw) -> dict:
    best = best or trophies
    return {"id": i, "name": name, "power": 11, "prestigeLevel": best // 1000, "trophies": trophies,
            "highestTrophies": best, "gears": [1, 2], "hyperCharges": [1], "starPowers": [1, 2], "gadgets": [1],
            "buffies": {"gadget": True, "starPower": False, "hyperCharge": False}, **kw}


def player(**kw) -> dict:
    return {"name": "JAI", "nameColor": "0xffa2e3fe", "icon": {"id": 28000890}, "trophies": 2916,
            "highestTrophies": 3000, "totalPrestigeLevel": 2, "ranked": 15, "rankedPoints": 5793, "highestRanked": 16,
            "highestRankedPoints": 7848, "expLevel": 312, "3vs3Victories": 20642, "soloVictories": 2146,
            "duoVictories": 6038, "creationYear": 2020, "playedHours": 1188.8, "highestWinStreak": 28,
            "club": {"tag": f"#{CLUB_TAGS[0]}", "name": "TPCD", "badgeId": 8000053},
            "brawlers": [brawler(2, "8-BIT", 916, power=9, hyperCharges=[], buffies=None),
                         brawler(1, "THUNDER FROGS", 2000, 2010)], **kw}


def battle(minute: int = 0, *, name: str = "BO", kind: str | None = "ranked", mode: str = "brawlBall", **kw) -> dict:
    me = {"tag": TAG, "brawler": {"name": name}}
    return {"battleTime": f"20270101T12{minute:02}00.000Z", "event": {"mode": mode, "map": "Pinhole Punt"},
            "battle": {"mode": mode, "type": kind, "teams": [[me], [{"tag": "#9"}]], **kw}}


def text_of(view: discord.ui.LayoutView) -> str:
    return "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay))


class StatsTests(unittest.TestCase):
    def test_reads_a_profile(self) -> None:
        s = read_stats(TAG, player(), GAME)
        self.assertEqual((s.name, s.color, s.trophies, s.best_trophies, s.hours), ("JAI", (162, 227, 254), 2916, 3000, 1189))
        self.assertEqual([(b.name, b.trophies) for b in s.brawlers], [("Thunder Frogs", 2000), ("8-Bit", 916)])
        self.assertEqual(s.collection, (
            ("Brawlers", 2, 3), ("Power 11", 1, 2), ("Prestige 1+", 1, 2), ("Hypercharges", 1, 2),
            ("Star Powers", 4, 4), ("Gadgets", 2, 4), ("Gears", 4, 13), ("Buffies", 1, 3)))

    def test_missing_fields_and_no_brawler_list(self) -> None:
        empty = read_stats(TAG, {"name": "x"}, GAME)
        self.assertEqual((empty.trophies, empty.ranked, empty.club, empty.brawlers, empty.icon), (0, None, "", (), None))
        unknown = dict((label, (have, total)) for label, have, total in read_stats(TAG, player(), []).collection)
        self.assertEqual(unknown["Star Powers"], (4, 0))  # not 4 out of 4
        self.assertEqual(unknown["Power 11"], (1, 2))

    def test_names(self) -> None:
        self.assertEqual([pr.brawler_name(n) for n in ("R-T", "MR. P", "LARRY & LAWRIE", "EL PRIMO")],
                         ["R-T", "Mr. P", "Larry & Lawrie", "El Primo"])
        self.assertEqual([pr.mode_name(m) for m in ("brawlBall", "megaBoss5P", "basketBrawl2V2", "")],
                         ["Brawl Ball", "Mega Boss 5P", "Basket Brawl 2v2", "Unknown mode"])

    def test_prestige_counts_from_current_trophies(self) -> None:
        close = near_prestige(read_stats(TAG, player(), GAME))
        self.assertEqual([(b.name, b.to_prestige, b.prestige + 1) for b in close], [("8-Bit", 84, 1), ("Thunder Frogs", 1000, 3)])

    def test_seasons(self) -> None:
        last = {"timestamp": NOW - 20 * 86400, "trophyStart": 110, "trophyEnd": 150, "push": 40}
        self.assertEqual(season_gains(200, [last], NOW), (50, 40))
        self.assertEqual(season_gains(200, [], NOW), (None, None))
        self.assertEqual(season_gains(200, [{**last, "timestamp": NOW - 90 * 86400}], NOW), (None, None))
        self.assertEqual([season_label({"timestamp": t}) for t in (1796277924, 1793858472, 1790835016)],
                         ["Nov", "Oct", "Sep"])


class BattleTests(unittest.TestCase):
    def read(self, *items: dict):
        return read_battles(TAG, items)

    def test_team_battles(self) -> None:
        fights = self.read(
            battle(1, result="defeat", trophyChange=-7), battle(3, result="victory", trophyChange=18, starPlayer={"tag": TAG}),
            battle(2, result="defeat"), battle(4, result="draw"), battle(5, result="victory", kind="soloRanked", name="NITA"),
            battle(6, result="victory", kind="friendly"), battle(7, kind="ranked"), {"battleTime": "bad"})
        self.assertEqual([f.change for f in fights], [None, 0, 18, 0, -7])  # newest first, no friendlies
        self.assertTrue(fights[0].ranked)
        record = sum_up(fights)
        self.assertEqual((record.wins, record.losses, record.draws, record.trophies, record.stars), (2, 2, 1, 11, 1))
        self.assertEqual(record.brawlers, [("Bo", 1, 4), ("Nita", 1, 1)])

    def test_showdown_and_duels(self) -> None:
        solo = battle(1, mode="soloShowdown", rank=6, trophyChange=2)
        solo["battle"]["players"] = [{"tag": TAG, "brawler": {"name": "LEON"}}] + [{"tag": f"#{i}"} for i in range(9)]
        del solo["battle"]["teams"]
        duo = battle(2, mode="duoShowdown", rank=3)
        duo["battle"]["teams"] = [[{"tag": TAG, "brawler": {"name": "LEON"}}]] + [[{"tag": "#1"}]] * 4
        duel = battle(3, mode="duels", result="victory", kind="ranked")
        duel["battle"]["players"] = [{"tag": TAG, "brawlers": [{"name": "BO", "trophyChange": 5}, {"name": "NITA", "trophyChange": -2}]}]
        del duel["battle"]["teams"]
        fights = self.read(solo, duo, duel)
        self.assertEqual([(f.brawler, f.won, f.place, f.change) for f in fights],
                         [("Bo, Nita", True, None, 3), ("Leon", False, 3, 0), ("Leon", True, 6, 2)])

    def test_text(self) -> None:
        text = mod.battles_text(self.read(battle(1, result="victory", trophyChange=1018, starPlayer={"tag": TAG}), battle(2, result="defeat", trophyChange=-8)))
        self.assertIn("**1** won\u2003**1** lost\u2003**50%** win rate\n**+1,010** trophies\u2003Star player **1** time\n", text)
        self.assertIn("🟢 **Bo**\u2003Won +1,018 ⭐\n-# Brawl Ball, Pinhole Punt\u2003<t:1798804860:R>", text)
        self.assertIn("isn't available", mod.battles_text(None))
        self.assertIn("No recent battles", mod.battles_text([]))


class CardTests(unittest.TestCase):
    def test_odd_profiles_still_draw(self) -> None:
        art = {"icon": b"not an image", "badge": None}
        for data, game in ((player(), GAME), (player(), []), ({"name": "🔥"}, []),
                           (player(name="W" * 60, trophies=10**7, ranked=22, club={"tag": "#1", "name": "神" * 20}), GAME)):
            for gains in (Gains(), Gains(-10**6, 0, 10**6, 5)):
                size = Image.open(render_profile_card(read_stats(TAG, data, game), gains, "Vice President", art)).size
                self.assertEqual(size[0], 1000)
        for bars in ([("Now", 0)], [("Jan", -5), ("Now", 12_345)], [("Jan", 1)] * 12):
            self.assertEqual(Image.open(render_season_chart("x", bars)).size, (1000, 540))


class CogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.dir.name) / "x.db")
        await self.db.connect()
        season = {"timestamp": time.time() - 20 * 86400, "trophyEnd": 2500, "push": 300}
        self.api = SimpleNamespace(
            player=mock.AsyncMock(return_value=player()), battlelog=mock.AsyncMock(return_value=[battle(1, result="victory", trophyChange=8)]),
            brawlers=mock.AsyncMock(return_value=GAME), seasons=mock.AsyncMock(return_value=[season]),
            push=mock.AsyncMock(return_value={"trophiesDaily": 2900, "trophiesWeekly": 2800, "trophiesSeason": 1}),
            image=mock.AsyncMock(return_value=None))
        club = {"members": [{"tag": TAG, "name": "JAI", "role": "senior", "trophies": 2916}]}
        self.links = {t: Account(t, 1, name=n, trophies=x) for t, n, x in ((TAG, "JAI", 2916), ("#2YY", "alt", 9))}
        cogs = {"ClubOverview": SimpleNamespace(api=self.api, snapshots=lambda: {CLUB_TAGS[0]: (club, 1.0)}),
                "Verification": SimpleNamespace(links=self.links, of=lambda i: [a for a in self.links.values() if a.user_id == i])}
        self.cog = Profile(SimpleNamespace(db=self.db, get_cog=cogs.get))
        self.today = report_day(time.time(), config.tz)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.dir.cleanup()

    def click(self, user: int = 1) -> SimpleNamespace:
        return SimpleNamespace(
            user=SimpleNamespace(id=user), response=SimpleNamespace(defer=mock.AsyncMock(), send_message=mock.AsyncMock()),
            followup=SimpleNamespace(send=mock.AsyncMock()), edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock())

    async def test_me(self) -> None:
        i = self.click()
        await Profile.me.callback(self.cog, i)
        self.api.player.assert_awaited_once_with(TAG)  # the one with the most trophies
        sent = i.followup.send.await_args.kwargs
        self.assertEqual([f.filename for f in sent["files"]], ["profile.png"])
        self.assertIn("Last battle <t:", text_of(sent["view"]))
        menus = [c.item for c in sent["view"].walk_children() if isinstance(c, (PageMenu, AccountMenu))]
        self.assertEqual([m.custom_id for m in menus], ["tpcd:me:1:2PP", "tpcd:meacc:1:overview"])
        for m, cls in zip(menus, (PageMenu, AccountMenu)):
            self.assertTrue(cls.__discord_ui_compiled_template__.fullmatch(m.custom_id))
        loaded = self.cog._loaded[TAG][1]
        self.assertEqual((loaded.place, loaded.gains), ("Senior", Gains(16, 116, 416, 300)))

    async def test_me_without_an_account(self) -> None:
        i = self.click(7)
        await Profile.me.callback(self.cog, i)
        self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
        self.assertIn("tpcd:bs:verify", str(i.response.send_message.await_args.kwargs["view"].to_components()))
        self.api.player.assert_not_awaited()

    async def test_gains_agree_with_club_progress(self) -> None:
        week = period_start(self.today, "week")
        await self.db.save_member_trophies(week.isoformat(), [(TAG, CLUB_TAGS[0], 2000)])
        await self.db.save_member_trophies(self.today.isoformat(), [(TAG, CLUB_TAGS[0], 2910)])
        loaded = await self.cog.load(1, TAG)
        start = 2000 if week == self.today else 2910
        self.assertEqual((loaded.gains.today, loaded.gains.week), (2916 - start, 916))
        self.api.push.assert_not_awaited()  # nothing left to ask for

    async def test_a_start_from_just_now_says_nothing(self) -> None:
        self.api.push.return_value = {"trophiesDaily": 2916, "timestampDaily": time.time() - 5,
                                      "trophiesWeekly": 2800, "timestampWeekly": time.time() - 9000}
        self.assertEqual((await self.cog.load(1, TAG)).gains, Gains(None, 116, 416, 300))

    async def test_works_without_history(self) -> None:
        for call in (self.api.seasons, self.api.push, self.api.battlelog, self.api.brawlers):
            call.side_effect = ApiError("used up", 429)
        for page in mod.PAGES:
            view, _ = await self.cog.build(1, TAG, page)
            self.assertTrue(text_of(view))
        self.assertEqual(self.cog._loaded[TAG][1].gains, Gains())

    async def test_menu_edits_your_own_and_copies_others(self) -> None:
        own, other = self.click(1), self.click(2)
        await self.cog.turn(own, 1, TAG, "brawlers")
        sent = own.edit_original_response.await_args.kwargs
        self.assertEqual(sent["attachments"], [])  # takes the image down
        self.assertIn("1. **Thunder Frogs**\u20032,000\u2003best 2,010", text_of(sent["view"]))
        self.assertIn("**8-Bit**\u200384 trophies to prestige 1", text_of(sent["view"]))
        await self.cog.turn(other, 1, TAG, "seasons")
        other.edit_original_response.assert_not_awaited()
        sent = other.followup.send.await_args.kwargs
        self.assertTrue(sent["ephemeral"])
        self.assertIn("tpcd:me:2:2PP", str(sent["view"].to_components()))
        self.assertEqual(sent["files"][0].filename, "seasons.png")
        self.api.player.assert_awaited_once()  # flipping pages doesn't ask again

    async def test_problems_are_private(self) -> None:
        for status, words in ((404, "No player has the tag"), (500, "isn't available")):
            self.api.player.side_effect, i = ApiError("x", status), self.click()
            await self.cog.show(i, "#2QQ")
            i.delete_original_response.assert_awaited_once()
            self.assertIn(words, i.followup.send.await_args.args[0])
            self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])

    async def test_stats_command(self) -> None:
        someone = SimpleNamespace(id=1, mention="<@1>")
        for kw, words in (({}, "Pick a member"), ({"tag": "swat"}, "doesn't look like"),
                          ({"member": SimpleNamespace(id=9, mention="<@9>")}, "<@9> hasn't linked")):
            i = self.click(5)
            await Profile.stats.callback(self.cog, i, **kw)
            self.assertIn(words, i.response.send_message.await_args.args[0])
        i = self.click(5)
        await Profile.stats.callback(self.cog, i, member=someone)
        self.assertIn("tpcd:me:5:2PP", str(i.followup.send.await_args.kwargs["view"].to_components()))

    async def test_lookups_are_limited(self) -> None:
        for n in range(mod.LOOKUPS):
            await self.cog.load(1, f"#2{n}")
        with self.assertRaises(mod.Refused):
            await self.cog.load(1, "#2YYY")
        await self.cog.load(1, "#20")  # already loaded
        await self.cog.load(2, "#2YYY")

    async def test_fits_in_a_message(self) -> None:
        names = ["W" * 20 + str(i) for i in range(12)]
        self.api.player.return_value = player(name="[" * 30, brawlers=[brawler(i, n, 1900 - i, 2999) for i, n in enumerate(names, 1)])
        self.api.battlelog.return_value = [battle(i, name=names[i % 12], result="victory", trophyChange=-10**4) for i in range(25)]
        for page in mod.PAGES:
            view, _ = await self.cog.build(1, TAG, page)
            self.assertLess(len(text_of(view)), 4000)
            self.assertLessEqual(len(list(view.walk_children())), 40)
            json.dumps(view.to_components())


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_requests_have_their_own_allowance(self) -> None:
        client = BrawlToolsClient("key")
        self.addAsyncCleanup(client.close)
        reset = str(int(time.time()) + 1000)
        client._read_quota({"x-ratelimit-scope": "default", "x-ratelimit-daily-remaining": "900", "x-ratelimit-daily-reset": reset})
        client._read_quota({"x-ratelimit-scope": "heavy", "x-ratelimit-daily-remaining": "6", "x-ratelimit-daily-reset": reset})
        self.assertEqual(client.daily_remaining, 900)
        with mock.patch.object(client, "_get", mock.AsyncMock(return_value={"items": [1]})) as get:
            self.assertEqual(await client.seasons(TAG), [1])
            client._read_quota({"x-ratelimit-scope": "heavy", "x-ratelimit-daily-remaining": "5", "x-ratelimit-daily-reset": reset})
            with self.assertRaises(ApiError):
                await client.push(TAG)
            get.assert_awaited_once()
            client._heavy_reset = time.time() - 1  # a new day
            client._heavy_next = 0
            await client.push(TAG)

    async def test_history_requests_retry_once(self) -> None:
        client = BrawlToolsClient("key")
        self.addAsyncCleanup(client.close)
        busy = ApiError("too fast", 429)
        with mock.patch("bot.brawltools.asyncio.sleep", mock.AsyncMock()):
            with mock.patch.object(client, "_get", mock.AsyncMock(side_effect=[busy, {"trophiesDaily": 5}])):
                self.assertEqual(await client.push(TAG), {"trophiesDaily": 5})
            for error, tries in ((busy, 2), (ApiError("down", 500), 1)):
                with mock.patch.object(client, "_get", mock.AsyncMock(side_effect=error)) as get:
                    with self.assertRaises(ApiError):
                        await client.push(TAG)
                    self.assertEqual(get.await_count, tries)


if __name__ == "__main__":
    unittest.main()
