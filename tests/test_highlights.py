from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from bot.accounts import Account
from bot.cogs import highlights as mod
from bot.cogs.highlights import Highlights, trophy_mark
from bot.db import Database
from tests.test_boards import C1, C2, member, snaps, text_of

MONDAY = date(2026, 12, 28)


class HighlightTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "h.db")
        await self.db.connect()
        self.people = [member("#A", 59_000), member("#B", 40_000)]
        self.clubs = SimpleNamespace(
            snapshots=lambda: snaps(self.people), profiles={}, api=SimpleNamespace(image=mock.AsyncMock(return_value=None)),
            summaries=lambda: [SimpleNamespace(tag=C1, name="TPCD"), SimpleNamespace(tag=C2, name="TPCD²")])
        self.channel = SimpleNamespace(id=5, mention="#wins", send=mock.AsyncMock(),
                                       permissions_for=lambda who: SimpleNamespace(send_messages=True))
        avatar = SimpleNamespace(read=mock.AsyncMock(return_value=b"broken"))
        self.jai = SimpleNamespace(id=1, mention="<@1>", display_avatar=SimpleNamespace(replace=lambda **kw: avatar))
        cogs = {"ClubOverview": self.clubs, "Verification": SimpleNamespace(links={"#A": Account(tag="#A", user_id=1, name="A")})}
        self.bot = SimpleNamespace(db=self.db, get_cog=cogs.get, get_channel=lambda i: self.channel if i == 5 else None,
                                   get_guild=lambda i: SimpleNamespace(get_member=lambda u: self.jai if u == 1 else None))
        self.cog = Highlights(self.bot)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    def set(self, trophies: int, **profile) -> None:
        self.people[0] = member("#A", trophies)
        self.clubs.profiles = {"#A": profile} if profile else {}

    def interaction(self) -> SimpleNamespace:
        return SimpleNamespace(guild=SimpleNamespace(me=object()),
                               response=SimpleNamespace(send_message=mock.AsyncMock(), defer=mock.AsyncMock()),
                               followup=SimpleNamespace(send=mock.AsyncMock()))

    def test_marks(self) -> None:
        self.assertEqual([trophy_mark(n) for n in (49_999, 50_000, 59_999, 123_456)], [0, 50_000, 50_000, 120_000])

    async def test_milestones_start_from_now_and_come_once(self) -> None:
        self.set(59_000, highestTrophies=59_500, highestRanked=15)
        await Highlights.milestones.callback(self.cog, self.interaction(), self.channel)
        await self.cog.on_clubs_refreshed()
        self.channel.send.assert_not_awaited()  # nothing old
        self.set(60_010)
        await self.cog.on_clubs_refreshed()
        sent = self.channel.send.await_args.kwargs
        self.assertIn("passed **60,000** trophies", text_of(sent["view"]))
        self.assertEqual([u.id for u in sent["allowed_mentions"].users], [1])
        self.assertFalse(sent["allowed_mentions"].everyone or sent["allowed_mentions"].roles)
        for trophies in (59_000, 60_500):  # falling back and passing it again is no news
            self.set(trophies)
            await self.cog.on_clubs_refreshed()
        again = Highlights(self.bot)  # not after a restart either
        await again.cog_load()
        await again.on_clubs_refreshed()
        self.assertEqual(self.channel.send.await_count, 1)

    async def test_first_time_in_a_top_tier(self) -> None:
        self.set(59_000, highestRanked=15, highestTrophies=59_000)
        await Highlights.milestones.callback(self.cog, self.interaction(), self.channel)
        for best, posts in ((15, 0), (16, 1), (17, 1), (19, 2), (22, 3)):  # mythic III, legendary I and II, masters, pro
            self.set(59_000, highestRanked=best, highestTrophies=59_000)
            await self.cog.on_clubs_refreshed()
            self.assertEqual(self.channel.send.await_count, posts, best)
        self.assertIn("reached **Pro** for the first time", text_of(self.channel.send.await_args.kwargs["view"]))

    async def test_old_records_are_not_news(self) -> None:
        await Highlights.milestones.callback(self.cog, self.interaction(), self.channel)
        self.set(60_100)  # passed it, but their record isn't known yet
        await self.cog.on_clubs_refreshed()
        self.set(60_200, highestTrophies=75_000, highestRanked=19)
        await self.cog.on_clubs_refreshed()
        self.set(70_100)
        await self.cog.on_clubs_refreshed()
        self.channel.send.assert_not_awaited()
        self.set(80_100)
        await self.cog.on_clubs_refreshed()
        self.channel.send.assert_awaited_once()

    async def test_off_by_default(self) -> None:
        await self.cog.on_clubs_refreshed()
        await self.cog.on_club_new_day(MONDAY)
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.cog.reached, {})

    async def test_many_at_once_are_split(self) -> None:
        found = [(C1, {**member(f"#{n}", 60_000), "icon": {"id": 1}}, "passed **60,000** trophies") for n in range(23)]
        await self.cog._post_milestones(self.channel, found)
        self.assertEqual(self.channel.send.await_count, 3)
        for call in self.channel.send.await_args_list:
            self.assertLessEqual(call.kwargs["view"].total_children_count, 40)

    async def _week(self) -> None:
        self.people[:] = [member("#A", 900), member("#B", 800), member("#C", 700), member("#D", 600)]
        await self.db.save_member_trophies("2026-12-21", [("#A", C1, 100), ("#B", C1, 300), ("#D", C1, 50)])
        await self.db.save_member_trophies("2026-12-24", [("#C", C1, 600)])
        await self.db.save_member_trophies("2026-12-28", [("#A", C1, 400), ("#B", C1, 700), ("#C", C1, 650)])

    async def test_a_finished_week_ends_on_monday(self) -> None:
        await self._week()
        rows = await self.cog.week_gains(date(2026, 12, 21))
        # #D has no record on Monday, so nobody knows where their week ended.
        self.assertEqual([(e.tag, e.gain, e.trophies, e.new) for e in rows],
                         [("#B", 400, 700, False), ("#A", 300, 400, False), ("#C", 50, 650, True)])
        rows = await self.cog.week_gains(MONDAY, running=True)
        self.assertEqual([(e.tag, e.gain) for e in rows], [("#A", 500), ("#B", 100), ("#C", 50)])

    async def test_monday_post(self) -> None:
        await self._week()
        self.cog.channels = {"winners": 5}
        await self.cog.on_club_new_day(date(2026, 12, 29))
        self.channel.send.assert_not_awaited()
        await self.cog.on_club_new_day(MONDAY)
        sent = self.channel.send.await_args.kwargs
        text = text_of(sent["view"])
        self.assertIn("pushed the most this week", text)
        self.assertIn("**+400** trophies, 100 more than second place.", text)
        self.assertIn("3 members gained 750 trophies together", text)
        self.assertEqual([f.filename for f in sent["files"]], ["push.png"])
        self.assertEqual([u.id for u in sent["allowed_mentions"].users], [1])

    async def test_post_without_the_image(self) -> None:
        await self._week()
        rows = await self.cog.week_gains(date(2026, 12, 21))
        with mock.patch.object(mod, "render_winners_card", side_effect=OSError), self.assertLogs(mod.log, "ERROR"):
            view, files = await self.cog.winners_post(rows, date(2026, 12, 21))
        self.assertEqual(files, [])
        self.assertIn("+300", text_of(view))

    async def test_turning_off(self) -> None:
        for command, key in ((Highlights.milestones, "milestones"), (Highlights.winners, "winners")):
            await command.callback(self.cog, self.interaction(), self.channel)
            self.assertEqual(json.loads(await self.db.kv_get(mod.KEY))[key], 5)
            await command.callback(self.cog, self.interaction(), None)
            self.assertIsNone(json.loads(await self.db.kv_get(mod.KEY))[key])


if __name__ == "__main__":
    unittest.main()
