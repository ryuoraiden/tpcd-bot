from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

from bot.brawltools import ApiError
from bot.clubs import CLUB_TAGS, ClubEvent, history_events, period_start, report_day, trophy_gains
from bot.cogs import club_overview
from bot.cogs.club_logs import KV_KEY, ClubLogs
from bot.cogs.club_overview import HISTORY_KEY, ClubOverview
from bot.db import Database

A, B = CLUB_TAGS[0], CLUB_TAGS[1]
TZ = ZoneInfo("Asia/Kolkata")
FAKE_CONFIG = SimpleNamespace(brawltools_api_key="key", tz=TZ)


def log_item(kind: str, tag: str, at: float, **data) -> dict:
    return {"type": kind, "timestamp": at, "data": {"player": {"tag": tag, "name": "x", "trophies": 5, **data.pop("player", {})}, **data}}


class PureTests(unittest.TestCase):
    def test_history_events(self) -> None:
        items = [
            log_item("members", "#J", 300, joined=True, player={"role": "member"}),
            log_item("members", "#L", 200, joined=False, player={"role": "senior"}),
            log_item("role", "#R", 100, promoted=True, player={"role": {"old": "member", "new": "senior"}}),
            {"type": "requiredTrophies", "timestamp": 50, "data": {"old": 1, "new": 2}},  # not a member event
            log_item("members", "#X", 0, joined=True),  # no time
        ]
        got = [(e.kind, e.player, e.old, e.new, at) for e, at in history_events(A, items)]
        self.assertEqual(
            got,
            [("join", "#J", None, "member", 300.0), ("leave", "#L", "senior", None, 200.0),
             ("role", "#R", "member", "senior", 100.0)],
        )

    def test_days_start_at_midnight_local(self) -> None:
        def at(h: int, m: int = 0) -> float:
            return datetime(2026, 12, 14, h, m, tzinfo=TZ).timestamp()  # a Monday

        self.assertEqual(report_day(at(0, 0) - 60, TZ), date(2026, 12, 13))
        self.assertEqual(report_day(at(0, 0), TZ), date(2026, 12, 14))
        wednesday = date(2026, 12, 16)
        self.assertEqual(period_start(wednesday, "day"), wednesday)
        self.assertEqual(period_start(wednesday, "week"), date(2026, 12, 14))
        self.assertEqual(period_start(wednesday, "month"), date(2026, 12, 1))

    def test_gains(self) -> None:
        members = [
            {"tag": "#old", "name": "old", "trophies": 1500},
            {"tag": "#late", "name": "late", "trophies": 900},
            {"tag": "#moved", "name": "moved", "trophies": 700},
            {"tag": "#unseen", "name": "unseen", "trophies": 50},
        ]
        firsts = {
            "#old": ("2026-12-07", A, 1000),
            "#late": ("2026-12-09", A, 800),
            "#moved": ("2026-12-07", B, 600),
        }
        gains = trophy_gains(A, members, firsts, "2026-12-07")
        self.assertEqual(
            [(g.tag, g.gain, g.new) for g in gains],
            [("#old", 500, False), ("#late", 100, True), ("#moved", 100, True), ("#unseen", 0, True)],
        )


class FakeApi:
    daily_remaining = 3000
    daily_reset = time.time() + 3600

    def __init__(self) -> None:
        self.logs: dict[str, list[dict]] = {}
        self.log_calls = 0
        self.fail: dict[str, int] = {}

    async def club_log(self, tag: str) -> list[dict]:
        self.log_calls += 1
        if tag in self.fail:
            raise ApiError("nope", self.fail[tag])
        return self.logs.get(tag, [])


class CogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "bot.db")
        await self.db.connect()
        self.cog = ClubOverview(SimpleNamespace(db=self.db))
        self.cog.api = self.api = FakeApi()
        patcher = mock.patch.object(club_overview, "config", FAKE_CONFIG)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.temp_dir.cleanup()

    async def test_history_is_imported_once_without_duplicates(self) -> None:
        await self.db.add_club_events([({"club": A, "kind": "join", "player": "#seen"}, 10_000.0)])
        self.api.logs[A] = [
            log_item("members", "#seen", 9_000, joined=True),  # the bot already has this one
            log_item("members", "#old", 1_000, joined=True),
        ]
        self.api.fail[B] = 503  # down for now, retried next time
        await self.cog._import_history()
        joins = await self.db.latest_club_events("join", ["#seen", "#old"])
        self.assertEqual(joins, {"#seen": (A, 10_000.0), "#old": (A, 1_000.0)})
        self.assertEqual(json.loads(await self.db.kv_get(HISTORY_KEY)), sorted(set(CLUB_TAGS) - {B}))

        calls = self.api.log_calls
        await self.cog._import_history()  # only B is left
        self.assertEqual(self.api.log_calls, calls + 1)
        del self.api.fail[B]
        await self.cog._import_history()
        await self.cog._import_history()  # all done, no more requests
        self.assertEqual(self.api.log_calls, calls + 2)

    async def test_trophies_saved_at_the_first_check_of_the_day(self) -> None:
        self.cog._snapshots = {A: ({"members": [{"tag": "#p", "trophies": 100}]}, 50.0)}
        first = await self.cog._record_trophies(0)
        self.assertIsNotNone(first)
        self.cog._snapshots = {A: ({"members": [{"tag": "#p", "trophies": 999}]}, 60.0)}
        self.assertIsNone(await self.cog._record_trophies(0))  # same day
        self.assertEqual(await self.db.first_member_trophies("2000-01-01", ["#p"]), {"#p": (first.isoformat(), A, 100)})
        self.assertIsNone(await self.cog._record_trophies(100.0))  # nothing fetched since then

    async def test_progress_view(self) -> None:
        names = ["*_" * 8] * 30  # worst case: every character escaped
        members = [{"tag": f"#{i}", "name": names[i], "trophies": 90000 + i * 37, "role": "member"} for i in range(30)]
        self.cog._snapshots = {A: ({"name": "TPCD", "badgeId": 1, "members": members}, time.time())}
        self.cog.icons._custom = {n: f"<:{n}:{'9' * 19}>" for n in ("trophy", "members")}
        monday, next_monday = date(2026, 12, 7), date(2026, 12, 14)
        await self.db.save_member_trophies(
            monday.isoformat(), [(m["tag"], A, 90000 if i % 3 else m["trophies"] + 5) for i, m in enumerate(members[:25])]
        )
        await self.db.save_member_trophies("2026-12-09", [(m["tag"], A, 90000) for m in members[25:]])

        view = await self.cog.build_progress(A, monday, title="Weekly", span="during the week", end=next_monday)
        self.assertLessEqual(view.content_length(), 4000)
        self.assertLessEqual(view.total_children_count, 40)
        text = json.dumps(view.to_components(), ensure_ascii=False)
        for expected in ("🥇", "No progress", "🆕 joined the club during the week", "(-5)"):
            self.assertIn(expected, text)
        self.assertNotIn("Tracking started", text)
        # a day that only just began has nothing to compare against
        self.assertIsNone(await self.cog.build_progress(A, monday, title="x", span="x", end=monday))


class WeeklyPostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "bot.db")
        await self.db.connect()
        self.channel = SimpleNamespace(send=mock.AsyncMock())
        self.overview = SimpleNamespace(build_progress=mock.AsyncMock(return_value=object()))
        bot = SimpleNamespace(
            db=self.db, get_cog=lambda name: self.overview,
            get_partial_messageable=lambda cid, guild_id=None: self.channel,
        )
        self.cog = ClubLogs(bot)
        await self.db.kv_set(KV_KEY, json.dumps({"guild_id": 1, "channels": {A: 5}}))

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.temp_dir.cleanup()

    async def test_posts_on_mondays_for_logged_clubs(self) -> None:
        await self.cog.on_club_new_day(date(2026, 12, 15))  # Tuesday
        self.channel.send.assert_not_awaited()
        await self.cog.on_club_new_day(date(2026, 12, 14))
        self.overview.build_progress.assert_awaited_once()
        self.assertEqual(self.overview.build_progress.await_args.args, (A, date(2026, 12, 7)))
        self.channel.send.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
