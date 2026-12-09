from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from bot.brawltools import ApiError
from bot.clubs import (
    CLUB_TAGS,
    clean_name,
    ranked_budget,
    ranked_distribution,
    ranked_tier,
    short_number,
    summarize,
)
from bot.cogs.club_overview import KV_KEY, ClubOverview, OverviewView, RosterView
from bot.db import Database


def club_data(members: int = 30, name: str = "TPCD²", player: str = "Player") -> dict:
    roles = ["president", "vicePresident", "vicePresident", "senior"]
    return {
        "name": name,
        "description": "x" * 120,
        "type": "inviteOnly",
        "badgeId": 8000053,
        "requiredTrophies": 60000,
        "trophies": 2354880,
        "online": 3,
        "megaPig": {"id": 1, "totalWins": 95, "totalPlayed": 154},
        "members": [
            {
                "tag": f"#{name}{i}",
                "name": player,
                "role": roles[i] if i < len(roles) else "member",
                "trophies": 50000 + i,
            }
            for i in range(members)
        ],
    }


class ClubLogicTests(unittest.TestCase):
    def test_ranked_tier_boundaries(self) -> None:
        self.assertEqual(ranked_tier(1), ("bronze", "I"))
        self.assertEqual(ranked_tier(16), ("legendary", "I"))
        self.assertEqual(ranked_tier(21), ("masters", "III"))
        self.assertEqual(ranked_tier(22), ("pro", ""))
        for unranked in (None, 0, 23):
            self.assertIsNone(ranked_tier(unranked))

    def test_formatting(self) -> None:
        self.assertEqual(
            [short_number(n) for n in (534, 60000, 51432, 1707849)], ["534", "60k", "51.4k", "1.71M"]
        )
        self.assertEqual(clean_name("<c6>Shadows</c>\nx"), "Shadows x")
        self.assertEqual(clean_name(""), "?")

    def test_summary(self) -> None:
        data = club_data(members=17)
        club = summarize("T", data, {data["members"][0]["tag"]: 4, data["members"][1]["tag"]: 17})
        self.assertEqual((club.count, club.open_spots, club.vices, club.seniors), (17, 13, 2, 1))
        self.assertEqual((club.ranked_low, club.ranked_high), (4, 17))
        self.assertEqual(club.members[0]["trophies"], 50016)

    def test_summary_survives_missing_optional_fields(self) -> None:
        club = summarize("T", {"name": "x", "members": []}, {})
        self.assertEqual((club.president, club.pig_played, club.ranked_low), ("?", 0, None))

    def test_distribution_ignores_unranked(self) -> None:
        self.assertEqual(
            ranked_distribution([4, 5, 16, None, 0, 7]), [("legendary", 25), ("gold", 25), ("silver", 50)]
        )
        self.assertEqual(ranked_distribution([None]), [])

    def test_budget_never_eats_into_club_refreshes(self) -> None:
        kw = dict(clubs=7, interval=1800)
        # a full anonymous day: 500 - 336 for clubs - 20 margin = 144 spare
        self.assertEqual(ranked_budget(180, 0, remaining=500, seconds_to_reset=86400, **kw), 144)
        self.assertEqual(ranked_budget(0, 180, remaining=500, seconds_to_reset=86400, **kw), 3)
        self.assertEqual(ranked_budget(5, 180, remaining=300, seconds_to_reset=86400, **kw), 0)
        self.assertEqual(ranked_budget(5, 5, remaining=None, seconds_to_reset=0, **kw), 0)


class FakeApi:
    daily_remaining = 3000
    daily_reset = time.time() + 3600

    def __init__(self) -> None:
        self.fail: set[str] = set()
        self.player_calls = 0

    async def club(self, tag: str) -> dict:
        if tag in self.fail:
            raise ApiError("down", 503)
        return club_data(members=2, name=tag)

    async def player(self, tag: str) -> dict:
        self.player_calls += 1
        return {"name": "x", "ranked": 16}


class OverviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "bot.db")
        await self.db.connect()
        self.cog = ClubOverview(SimpleNamespace(db=self.db))
        self.cog.api = FakeApi()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.temp_dir.cleanup()

    async def test_refresh_persists_and_failed_club_keeps_old_data(self) -> None:
        await self.cog._refresh_clubs()
        before = self.cog.fetched_at(CLUB_TAGS[0])
        self.cog.api.fail.add(CLUB_TAGS[0])
        await self.cog._refresh_clubs()
        self.assertEqual(self.cog.fetched_at(CLUB_TAGS[0]), before)
        self.assertEqual(set(await self.db.club_snapshots()), set(CLUB_TAGS))
        self.assertEqual([c.tag for c in self.cog.summaries()], list(CLUB_TAGS))

    async def test_ranked_is_fetched_once_while_fresh(self) -> None:
        await self.cog._refresh_clubs()
        self.assertEqual(await self.cog._refresh_ranked(), 14)
        self.assertEqual(await self.cog._refresh_ranked(), 0)
        self.assertEqual(self.cog.api.player_calls, 14)
        self.assertEqual(len(await self.db.player_ranked()), 14)

    async def test_deleted_message_is_forgotten(self) -> None:
        await self.cog._refresh_clubs()
        await self.db.kv_set(KV_KEY, "{}")
        gone = discord.NotFound(SimpleNamespace(status=404, reason="x"), "gone")
        message = SimpleNamespace(guild=None, edit=mock.AsyncMock(side_effect=gone))
        with mock.patch.object(self.cog, "_saved_message", return_value=message):
            await self.cog.update_message()
        self.assertIsNone(await self.db.kv_get(KV_KEY))

    async def test_views_fit_discord_limits_in_the_worst_case(self) -> None:
        custom = {n: f"<:{n}:{'9' * 19}>" for n in (
            "trophy", "required", "members", "president", "vice", "senior", "megapig",
            "bronze", "silver", "gold", "diamond", "mythic", "legendary", "masters", "pro",
        )}
        self.cog.icons._custom = custom
        for tag in CLUB_TAGS:
            data = club_data(name=tag, player="*_" * 8)  # every character needs escaping
            self.cog._snapshots[tag] = (data, 1.0)
            for i, m in enumerate(data["members"]):
                self.cog._ranked[m["tag"]] = (i % 22 + 1, 1.0)
        overview = OverviewView(self.cog, "https://example.com/icon.png")
        self.assertTrue(overview.is_persistent())
        roster = RosterView(self.cog.summaries()[0], self.cog.ranked_map(), self.cog.icons, 1.0)
        for view in (overview, roster):
            self.assertLessEqual(view.content_length(), 4000)
            self.assertLessEqual(view.total_children_count, 40)

    async def test_empty_view_is_still_valid_for_registration(self) -> None:
        self.assertTrue(OverviewView(self.cog).is_persistent())


if __name__ == "__main__":
    unittest.main()
