"""/build, /events, /play and /compare."""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

import discord
from PIL import Image

from bot.accounts import Account
from bot.brawltools import ApiError
from bot.cogs import meta as mod
from bot.cogs.meta import EventsView, Meta, find_brawlers, play_text
from bot.cogs.profile import Profile
from bot.cogs.verification import Refused
from bot.compare_card import compare_rows, render_compare_card
from bot.meta import read_maps, suggest
from bot.profile import read_stats
from tests.test_profile import GAME, TAG, brawler, player, text_of

NOW = time.time()
NAMES = [{"id": 1, "name": "8-Bit", "locked": False}, {"id": 2, "name": "Bo", "locked": False},
         {"id": 3, "name": "Mr. P", "locked": False}, {"id": 4, "name": "Bolt", "locked": False},
         {"id": 5, "name": "Buzz Lightyear", "locked": True}]


def event(slot: int, high: dict[int, float] = {}, low: dict[int, float] = {}, **kw) -> dict:
    rates = lambda d: [{"brawlerId": i, "brawlerName": f"B{i}", "winRate": r} for i, r in d.items()]
    return {"slotId": slot, "mode": f"Mode {slot}", "mapName": f"Map_{slot}", "startTime": NOW - 60, "endTime": NOW + 3600,
            "gameMode": [{"imageUrl": "https://cdn.example/m.png"}], "mapUrl": "https://cdn.example/map.png",
            "winRateHigh": rates(high), "winRateLow": rates(low), **kw}


def stats(*brawlers: dict, **kw):
    return read_stats(TAG, player(brawlers=list(brawlers), **kw), GAME)


class SuggestTests(unittest.TestCase):
    def test_maps_drop_finished_events_and_sort_picks(self) -> None:
        maps = read_maps([event(1, {1: 50, 2: 60}), event(2, endTime=NOW - 1)], NOW)
        self.assertEqual([(m.slot, [p.id for p in m.high]) for m in maps], [(1, [2, 1])])
        self.assertEqual(read_maps(None, NOW), [])
        self.assertEqual(read_maps([{"endTime": NOW + 5}], NOW)[0].mode, "?")  # half empty answers don't crash

    def test_wins_go_by_rate_with_each_brawler_once(self) -> None:
        mine = stats(brawler(1, "A", 1500), brawler(2, "B", 400), brawler(3, "C", 900, power=5))
        maps = read_maps([event(1, {1: 60, 3: 90}, {2: 70}), event(2, {1: 65})], NOW)
        self.assertEqual([(s.brawler.name, s.map.slot, s.rate) for s in suggest(mine, maps)], [("B", 1, 70), ("A", 2, 65)])

    def test_rates_match_the_brawlers_trophies(self) -> None:
        maps = read_maps([event(1, {1: 60}, {1: 75})], NOW)
        self.assertEqual(suggest(stats(brawler(1, "A", 1500)), maps)[0].rate, 60)
        self.assertEqual(suggest(stats(brawler(1, "A", 300)), maps)[0].rate, 75)

    def test_at_most_two_per_map(self) -> None:
        mine = stats(*(brawler(i, f"N{i}", 100) for i in range(1, 6)))
        self.assertEqual(len(suggest(mine, read_maps([event(1, {}, {i: 50 + i for i in range(1, 6)})], NOW))), 2)

    def test_prestige_only_takes_close_ones(self) -> None:
        mine = stats(brawler(1, "Far", 100), brawler(2, "Near", 950), brawler(3, "Nearer", 1990))
        maps = read_maps([event(1, {3: 51}, {1: 80, 2: 55})], NOW)
        picks = suggest(mine, maps, "prestige")
        self.assertEqual([s.brawler.name for s in picks], ["Nearer", "Near"])
        text = play_text(mine, picks, "prestige")
        self.assertIn("**10** to prestige 2", text)
        self.assertIn("close to prestige", text)

    def test_nothing_fits(self) -> None:
        for goal in ("wins", "prestige"):
            self.assertIn("None of your", play_text(stats(brawler(1, "A", 5)), [], goal))


class BrawlerNameTests(unittest.TestCase):
    def test_finds_what_people_type(self) -> None:
        for text, first in (("8bit", "8-Bit"), ("mr p", "Mr. P"), ("BO", "Bo"), ("bol", "Bolt")):
            self.assertEqual(find_brawlers(NAMES, text)[0]["name"], first)
        self.assertEqual(find_brawlers(NAMES, "zzz"), [])
        self.assertEqual(find_brawlers(NAMES, "buzz"), [])  # not released for everyone
        self.assertEqual(len(find_brawlers(NAMES, "")), 4)


def interaction(user: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        user=SimpleNamespace(id=user, mention=f"<@{user}>"), data={},
        response=SimpleNamespace(defer=mock.AsyncMock(), send_message=mock.AsyncMock()),
        followup=SimpleNamespace(send=mock.AsyncMock()), delete_original_response=mock.AsyncMock(),
        edit_original_response=mock.AsyncMock())


class CogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.links = {TAG: Account(tag=TAG, user_id=1, name="JAI", trophies=5), "#8YY": Account(tag="#8YY", user_id=2, name="Bea", trophies=5)}
        self.api = SimpleNamespace(
            events=mock.AsyncMock(return_value={"activeEvents": [event(1, {}, {2: 61})], "upcomingEvents": [event(2)]}),
            best_build=mock.AsyncMock(return_value=b"jpg"), brawlers=mock.AsyncMock(return_value=GAME),
            player=mock.AsyncMock(side_effect=lambda tag: player(name=tag.strip("#"))), image=mock.AsyncMock(return_value=None))
        cogs = {"ClubOverview": SimpleNamespace(api=self.api),
                "Verification": SimpleNamespace(links=self.links, of=lambda i: [a for a in self.links.values() if a.user_id == i])}
        self.bot = SimpleNamespace(get_cog=cogs.get)
        self.profiles, self.cog = Profile(self.bot), Meta(self.bot)
        cogs["Profile"], cogs["Meta"] = self.profiles, self.cog

    async def test_events_list_and_one_map(self) -> None:
        i = interaction()
        await Meta.events.callback(self.cog, i)
        text = text_of(i.followup.send.await_args.kwargs["view"])
        self.assertIn("**Mode 1**", text)
        self.assertIn("B2 61%", text)
        await self.cog.turn(i, 1, "now", "1")
        view = i.edit_original_response.await_args.kwargs["view"]
        self.assertIn("**61.0%** wins", text_of(view))
        self.assertIn("Map\\_1", text_of(view))
        self.assertRegex(text_of(view), r"Ends <t:\d+:R>")
        # From one map, "Playing now" leads back to the list.
        back = next(c.item for c in view.walk_children() if getattr(c, "when", "") == "now" and hasattr(c.item, "label"))
        self.assertFalse(back.disabled)
        self.assertEqual(self.api.events.await_count, 1)  # cached

    async def test_others_get_a_private_copy(self) -> None:
        i = interaction(9)
        await self.cog.turn(i, 1, "next", None)
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        i.edit_original_response.assert_not_awaited()

    async def test_old_events_survive_an_outage(self) -> None:
        await self.cog.maps("now")
        self.cog._events = (-10_000, self.cog._events[1])
        self.api.events.side_effect = ApiError("down", 500)
        self.assertEqual(len(await self.cog.maps("now")), 1)
        self.cog._events = (0, {})
        with self.assertRaises(Refused):
            await self.cog.maps("now")

    def test_a_full_rotation_fits(self) -> None:
        maps = read_maps([event(n, {k: 70 for k in range(10)}, mapName="A long map name " * 3) for n in range(25)], NOW)
        view = EventsView(maps, 1, "now", None)
        self.assertLessEqual(view.content_length(), 4000)
        EventsView([], 1, "next", None)

    async def test_play_uses_no_history_requests(self) -> None:
        i = interaction()
        await Meta.play.callback(self.cog, i, "wins")  # the fake API has no seasons or push
        text = text_of(i.followup.send.await_args.kwargs["view"])
        self.assertIn("What to play right now", text)
        self.assertIn("**8-Bit** in Mode 1", text)
        await Meta.play.callback(self.cog, i, "prestige")
        self.assertEqual(self.api.player.await_count, 1)

    async def test_play_without_an_account_or_data(self) -> None:
        i = interaction(7)
        await Meta.play.callback(self.cog, i)
        self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
        self.api.events.side_effect = ApiError("down", 500)
        i = interaction()
        await Meta.play.callback(self.cog, i)
        i.delete_original_response.assert_awaited_once()
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])

    async def test_build_is_cached(self) -> None:
        self.api.brawlers.return_value = NAMES
        for name in ("Bo", "bo"):
            i = interaction()
            await Meta.build.callback(self.cog, i, name)
            self.assertIn("Best build for Bo", text_of(i.followup.send.await_args.kwargs["view"]))
        self.api.best_build.assert_awaited_once_with(2)

    async def test_build_problems_stay_private(self) -> None:
        self.api.brawlers.return_value = NAMES
        for name, error, words in (("zzz", None, "don't know that brawler"), ("Bo", ApiError("x", 404), "no build"),
                                   ("Bo", ApiError("x", 429), "Try again later")):
            self.api.best_build.side_effect = error
            i = interaction()
            await Meta.build.callback(self.cog, i, name)
            self.assertIn(words, i.followup.send.await_args.args[0])
            self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])

    async def test_builds_kept_are_limited(self) -> None:
        with mock.patch.object(mod, "BUILDS_KEPT", 2), mock.patch.object(self.profiles, "allow"):
            for n in range(4):
                await self.cog._build_image(1, n)
        self.assertEqual(list(self.cog._builds), [2, 3])

    async def compare(self, user: int = 1, **kw) -> SimpleNamespace:
        i = interaction(user)
        await Profile.compare.callback(self.profiles, i, **kw)
        return i

    async def test_compare(self) -> None:
        one, two = (SimpleNamespace(id=n, mention=f"<@{n}>") for n in (1, 2))
        for kw in ({"member": two}, {"tag": "#8YY"}, {"member": one, "other": two}, {"member": one, "tag": "8yy"}):
            i = await self.compare(**kw)
            text = text_of(i.followup.send.await_args.kwargs["view"])
            self.assertIn("2PP", text)
            self.assertIn("8YY", text)
        self.assertEqual(self.api.player.await_count, 2)  # the rest came from the cache

    async def test_compare_two_others_without_an_account_of_your_own(self) -> None:
        one, two = (SimpleNamespace(id=n, mention=f"<@{n}>") for n in (1, 2))
        i = await self.compare(7, member=one, other=two)
        i.followup.send.assert_awaited_once()

    async def test_compare_problems(self) -> None:
        one, two, none = (SimpleNamespace(id=n, mention=f"<@{n}>") for n in (1, 2, 7))
        for user, kw, words in ((1, {}, "two different"), (1, {"member": one}, "two different"), (7, {"member": two}, "/verify"),
                                (1, {"member": none}, "hasn't linked"), (1, {"tag": "!!"}, "player tag"),
                                (1, {"member": one, "other": two, "tag": "#8YY"}, "two different")):
            i = await self.compare(user, **kw)
            self.assertIn(words, i.response.send_message.await_args.args[0])
        self.api.player.assert_not_awaited()


class CompareCardTests(unittest.TestCase):
    def test_rows_say_who_is_ahead(self) -> None:
        a, b = read_stats(TAG, player(), GAME), read_stats("#8YY", player(trophies=1, soloVictories=9999, ranked=None, rankedPoints=0), GAME)
        ahead = {label: side for label, *_, side in compare_rows(a, b)}
        self.assertEqual((ahead["Trophies"], ahead["Solo wins"], ahead["3v3 wins"], ahead["Ranked elo"]), (-1, 1, 0, -1))

    def test_draws(self) -> None:
        a = read_stats(TAG, player(name="A very long name that never ends 龍神 🔥"), GAME)
        b = read_stats("#8YY", {"name": "", "brawlers": []}, ())
        self.assertEqual(Image.open(render_compare_card(a, b, ({}, {"icon": b"broken"}))).format, "PNG")


if __name__ == "__main__":
    unittest.main()
