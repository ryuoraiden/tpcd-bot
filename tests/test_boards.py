from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from bot.accounts import Account
from bot.boards import BOARDS, build_board
from bot.clubs import CLUB_TAGS, period_start, report_day
from bot.cogs import boards as mod
from bot.cogs.boards import BoardButton, BoardMenu, Boards
from bot.cogs.club_overview import ClubOverview, Icons
from bot.cogs.levels import Levels
from bot.config import config
from bot.db import Database

C1, C2 = CLUB_TAGS[:2]


def member(tag: str, trophies: int, name: str | None = None) -> dict:
    return {"tag": tag, "name": name or tag.strip("#"), "trophies": trophies, "role": "member"}


def snaps(one: list[dict], two: list[dict] = (), at: tuple[float, float] = (1.0, 2.0)) -> dict:
    return {C1: ({"name": "TPCD", "members": list(one)}, at[0]), C2: ({"name": "TPCD²", "members": list(two)}, at[1])}


def text_of(view: discord.ui.LayoutView) -> str:
    return "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay))


class BoardTests(unittest.TestCase):
    def order(self, *args, **kw) -> list[str]:
        return [e.tag for e in build_board(*args, **kw)]

    def test_trophies_cover_every_club(self) -> None:
        self.assertEqual(self.order("trophies", snaps([member("#A", 5), member("#B", 9)], [member("#C", 7)])), ["#B", "#C", "#A"])

    def test_someone_who_just_moved_counts_once(self) -> None:
        rows = build_board("trophies", snaps([member("#A", 5)], [member("#A", 6)]))
        self.assertEqual([(e.club, e.trophies) for e in rows], [(C2, 6)])
        rows = build_board("trophies", snaps([member("#A", 5)], [member("#A", 6)], at=(3.0, 2.0)))
        self.assertEqual([(e.club, e.trophies) for e in rows], [(C1, 5)])

    def test_ranked_goes_by_rank_then_elo(self) -> None:
        people = snaps([member(t, n) for t, n in (("#A", 1), ("#B", 2), ("#C", 3), ("#D", 4), ("#E", 5))])
        self.assertEqual(self.order("ranked", people, ranked={"#A": 15, "#B": 16, "#C": 15, "#D": None}, elo={"#A": 5900, "#C": 5800}),
                         ["#B", "#A", "#C"])  # no rank, no place

    def test_push(self) -> None:
        people = snaps([member("#A", 100), member("#B", 200), member("#C", 300), member("#D", 50)])
        firsts = {"#A": ("2026-12-28", C1, 40), "#B": ("2026-12-30", C1, 90), "#C": ("2026-12-28", C2, 310)}
        rows = build_board("week", people, firsts=firsts, since="2026-12-28")
        self.assertEqual([(e.tag, e.gain, e.new) for e in rows], [("#B", 110, True), ("#A", 60, False)])


class CogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.dir.name) / "x.db")
        await self.db.connect()
        now = time.time()
        self.snaps = snaps([member(f"#{i}", 1000 * i, f"p{i}") for i in range(1, 16)], [member("#ME", 8500, "me")], (now, now - 300))
        self.ranked, self.elo, self.links = {"#ME": 15, "#1": 22}, {"#ME": 5793}, {"#ME": Account("#ME", 7, name="me")}
        overview = SimpleNamespace(
            snapshots=lambda: self.snaps, ranked_map=lambda: self.ranked, elo_map=lambda: self.elo, icons=Icons(),
            summaries=lambda: [SimpleNamespace(tag=C1, name="TPCD"), SimpleNamespace(tag=C2, name="TPCD²")])
        self.bot = SimpleNamespace(db=self.db, get_cog={
            "ClubOverview": overview, "Verification": SimpleNamespace(of=lambda i: [a for a in self.links.values() if a.user_id == i])}.get)
        self.cog = Boards(self.bot)
        self.guild = SimpleNamespace(icon=None)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.dir.cleanup()

    def click(self, user: int) -> SimpleNamespace:
        return SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=user),
                               response=SimpleNamespace(send_message=mock.AsyncMock(), edit_message=mock.AsyncMock()))

    async def test_pages_and_your_own_place(self) -> None:
        text = text_of(await self.cog.build(self.guild, 7, "trophies", 0))
        self.assertIn("🥇 **\u2068[p15](https://brawltools.net/player/15)\u2069**\n-# 🏆\u00a0**15,000**\u2003TPCD\n", text)
        self.assertIn("**#8** **\u2068[me](https://brawltools.net/player/ME)\u2069**  (you)\n-# 🏆\u00a0**8,500**\u2003TPCD²", text)
        self.assertIn("You're **#8** of 16 with 🏆\u00a0**8,500**", text)
        self.assertIn("**#11**", text_of(await self.cog.build(self.guild, 7, "trophies", 99)))  # past the end
        self.assertIn("**#8**", text_of(await self.cog.build(self.guild, 7, "trophies", "me")))
        self.assertIn("`/verify`", text_of(await self.cog.build(self.guild, 9, "trophies", 0)))

    async def test_ranked_text(self) -> None:
        text = text_of(await self.cog.build(self.guild, 7, "ranked", 0))
        self.assertIn("**Pro**\u2003TPCD\n", text)  # elo not known yet
        self.assertIn("**Mythic III**\u20035,793 elo\u2003TPCD²", text)
        self.ranked = {}
        self.assertIn("No ranked data yet", text_of(await self.cog.build(self.guild, 7, "ranked", 0)))

    async def test_push_uses_the_midnight_records(self) -> None:
        today = report_day(time.time(), config.tz)
        month = period_start(today, "month")
        await self.db.save_member_trophies((month - timedelta(days=1)).isoformat(), [("#ME", C2, 1)])  # too old to count
        await self.db.save_member_trophies(today.isoformat(), [("#ME", C2, 8000), ("#3", C1, 3000)])
        text = text_of(await self.cog.build(self.guild, 7, "day", 0))
        self.assertIn("🥇 **\u2068[me]", text)
        self.assertIn("**+500**\u2003🏆\u00a08,500\u2003TPCD²", text)
        self.assertIn("You're **#1** of 1 with **+500** trophies", text)
        self.assertNotIn("p3", text)
        self.assertNotIn("🆕", text)
        if month != today:
            self.assertIn("🆕 joined since", text_of(await self.cog.build(self.guild, 7, "month", 0)))

    async def test_push_before_anyone_played(self) -> None:
        self.assertIn("Nobody has gained trophies yet", text_of(await self.cog.build(self.guild, 7, "day", 0)))

    async def test_clicks(self) -> None:
        own, other = self.click(7), self.click(8)
        await self.cog.turn(own, 7, "trophies", 1)
        own.response.edit_message.assert_awaited_once()
        await self.cog.turn(other, 7, "ranked", 0)
        self.assertTrue(other.response.send_message.await_args.kwargs["ephemeral"])
        view = other.response.send_message.await_args.kwargs["view"]
        for item in view.walk_children():
            if isinstance(item, (BoardButton, BoardMenu)):
                self.assertTrue(type(item).__discord_ui_compiled_template__.fullmatch(item.item.custom_id))
                self.assertEqual(item.owner, 8)
        ids = [c.item.custom_id for c in view.walk_children() if isinstance(c, BoardButton)]
        self.assertEqual(len(ids), len(set(ids)))

    async def test_commands(self) -> None:
        show = mock.AsyncMock()
        levels = SimpleNamespace(bot=SimpleNamespace(get_cog=lambda name: SimpleNamespace(show=show)))
        await Levels.leaderboard_trophies.callback(levels, 1)
        await Levels.leaderboard_ranked.callback(levels, 1, page=3)
        await Levels.leaderboard_push.callback(levels, 1)
        await Levels.leaderboard_push.callback(levels, 1, period="month", page=2)
        self.assertEqual([c.args[1:] for c in show.await_args_list], [("trophies", 0), ("ranked", 2), ("week", 0), ("month", 1)])
        i = self.click(7)
        await self.cog.show(i, "week", 0)
        self.assertFalse(i.response.send_message.await_args.kwargs["allowed_mentions"].users)
        self.snaps = {}
        await self.cog.show(i, "week", 0)
        self.assertIn("No club data yet", i.response.send_message.await_args.args[0])

    async def test_fits_in_a_message(self) -> None:
        self.snaps = snaps([member(f"#{'2' * 9}{i}", 10**6 + i, "[" + "W" * 28 + "🔥") for i in range(30)])
        for board in BOARDS:
            view = await self.cog.build(self.guild, 7, board, 0)
            self.assertLess(len(text_of(view)), 4000)
            self.assertLessEqual(len(list(view.walk_children())), 40)
            json.dumps(view.to_components())


class EloTests(unittest.IsolatedAsyncioTestCase):
    async def test_ranks_saved_before_elo_are_read_again_once(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            db = Database(Path(d) / "x.db")
            await db.connect()
            for tag, ranked in (("#A", 15), ("#B", None)):
                await db.save_player_ranked(tag, ranked, time.time())
            self.assertEqual(await db.player_elo(), {})
            cog = ClubOverview(SimpleNamespace(db=db))
            cog._snapshots = snaps([member("#A", 1), member("#B", 2)])
            cog._ranked, cog._elo = await db.player_ranked(), await db.player_elo()
            player = mock.AsyncMock(return_value={"ranked": 16, "rankedPoints": 6100})
            cog.api = SimpleNamespace(player=player, daily_remaining=3000, daily_reset=time.time() + 3600)
            self.assertEqual((await cog._refresh_ranked(), await cog._refresh_ranked()), (1, 0))
            player.assert_awaited_once_with("#A")
            self.assertEqual((await db.player_elo(), cog.elo_map()), ({"#A": 6100}, {"#A": 6100}))
            await db.close()


if __name__ == "__main__":
    unittest.main()
