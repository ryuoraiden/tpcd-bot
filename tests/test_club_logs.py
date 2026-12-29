from __future__ import annotations

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from bot.clubs import CLUB_TAGS, MOVE_WINDOW, ClubChanges, ClubEvent, diff_club, link_moves
from bot.cogs.club_overview import player_link
from bot.cogs.club_logs import KV_KEY, LEFT, JOINED, ClubLogs, log_views
from bot.cogs.club_overview import ClubOverview
from bot.db import Database

A, B = CLUB_TAGS[0], CLUB_TAGS[1]


def member(tag: str, role: str = "member", trophies: int = 60000, name: str | None = None) -> dict:
    return {"tag": tag, "name": name or f"P{tag}", "role": role, "trophies": trophies}


def club(name: str, *members: dict, **extra) -> dict:
    data = {
        "name": name,
        "description": "Be active",
        "type": "inviteOnly",
        "badgeId": 8000053,
        "requiredTrophies": 60000,
        "trophies": 1,
        "members": list(members),
    }
    data.update(extra)
    return data


class DiffTests(unittest.TestCase):
    def test_members_and_settings(self) -> None:
        old = club("TPCD", member("#P", "president"), member("#S", "senior"), member("#L", trophies=5))
        new = club(
            "TPCD",
            member("#P", "president"),
            member("#S", "vicePresident"),
            member("#J1", trophies=1),
            member("#J2", trophies=9),
            type="open",
            requiredTrophies=65000,
            description="<c4>Be</c> active",  # only a colour tag changed
        )
        events = diff_club(A, old, new)
        self.assertEqual(
            [(e.kind, e.player) for e in events],
            [("join", "#J2"), ("join", "#J1"), ("leave", "#L"), ("role", "#S"), ("type", ""), ("required", "")],
        )
        self.assertEqual((events[3].old, events[3].new), ("senior", "vicePresident"))
        self.assertEqual((events[5].old, events[5].new), (60000, 65000))

    def test_field_missing_from_one_response_is_not_a_change(self) -> None:
        old = club("TPCD", member("#P"))
        new = club("TPCD", member("#P"))
        del new["description"]
        self.assertEqual(diff_club(A, old, new), [])


class LinkTests(unittest.TestCase):
    def test_same_check_move(self) -> None:
        events = [ClubEvent(A, "leave", "#X"), ClubEvent(B, "join", "#X")]
        leave, join = link_moves(events, {}, {}, 1000.0)
        self.assertEqual((leave.other_club, join.other_club), (B, A))

    def test_earlier_leave(self) -> None:
        now = 10 * MOVE_WINDOW
        join = [ClubEvent(B, "join", "#X")]
        self.assertEqual(link_moves(join, {"#X": (A, now - 3600)}, {}, now)[0].other_club, A)
        # too long ago to call it a move...
        self.assertEqual(link_moves(join, {"#X": (A, now - MOVE_WINDOW - 1)}, {}, now)[0].other_club, "")
        # ...but coming back to the same club is always a rejoin
        self.assertEqual(link_moves(join, {"#X": (B, 0.0)}, {}, now)[0].other_club, B)

    def test_time_in_club_only_counts_a_join_to_that_club(self) -> None:
        leave = [ClubEvent(A, "leave", "#X")]
        self.assertEqual(link_moves(leave, {}, {"#X": (A, 50.0)}, 100.0)[0].joined_at, 50.0)
        self.assertIsNone(link_moves(leave, {}, {"#X": (B, 50.0)}, 100.0)[0].joined_at)


class FakeApi:
    daily_remaining = 3000
    daily_reset = time.time() + 3600

    def __init__(self) -> None:
        self.clubs = {tag: club(f"C{i}", member(f"#{i}P", "president")) for i, tag in enumerate(CLUB_TAGS)}

    async def club(self, tag: str) -> dict:
        return copy.deepcopy(self.clubs[tag])

    async def player(self, tag: str) -> dict:
        return {"name": "x", "ranked": 16}


class RecordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "bot.db")
        await self.db.connect()
        self.cog = ClubOverview(SimpleNamespace(db=self.db))
        self.cog.api = self.api = FakeApi()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.temp_dir.cleanup()

    async def test_changes_are_found_linked_and_stored(self) -> None:
        self.assertEqual(await self.cog._refresh_clubs(), [])  # first look: nothing to compare
        self.api.clubs[A]["members"].append(member("#X"))
        await self.cog._refresh_clubs()
        self.api.clubs[A]["members"].pop()
        self.api.clubs[B]["members"].append(member("#X"))
        changes = await self.cog._refresh_clubs()
        self.assertEqual([(c.tag, [e.kind for e in c.events]) for c in changes], [(A, ["leave"]), (B, ["join"])])
        leave, join = changes[0].events[0], changes[1].events[0]
        self.assertEqual((leave.other_club, join.other_club), (B, A))
        self.assertIsNotNone(leave.joined_at)
        self.assertEqual(set(await self.db.latest_club_events("join", ["#X"])), {"#X"})

    async def test_empty_member_list_is_ignored(self) -> None:
        await self.cog._refresh_clubs()
        self.api.clubs[A]["members"] = []
        self.assertEqual(await self.cog._refresh_clubs(), [])
        self.assertEqual(len(self.cog._snapshots[A][0]["members"]), 1)


def icons() -> SimpleNamespace:
    from bot.cogs.club_overview import Icons

    custom = Icons()
    custom._custom = {n: f"<:{n}:{'9' * 19}>" for n in (
        "trophy", "required", "members", "president", "vice", "senior", "megapig",
        "bronze", "silver", "gold", "diamond", "mythic", "legendary", "masters", "pro",
    )}
    return custom


class ViewTests(unittest.TestCase):
    def test_huge_batch_is_split_within_discord_limits(self) -> None:
        name = "*_" * 10  # every character needs escaping
        events = [ClubEvent(A, "join", f"#J{i}", name, 99999, new="member", other_club=B) for i in range(30)]
        events += [
            ClubEvent(A, "leave", f"#L{i}", name, 99999, old="senior", other_club=B, joined_at=1.0)
            for i in range(30)
        ]
        events += [ClubEvent(A, "description", old="a", new="*" * 300), ClubEvent(A, "type", old="open", new="closed")]
        names = {A: "TPCD", B: "TPCD²"}
        ranked = {f"#J{i}": 20 for i in range(30)}
        views = log_views(ClubChanges(A, events, 0.0, 9e5), None, names, ranked, icons())
        self.assertGreater(len(views), 1)
        for view in views:
            self.assertLessEqual(view.content_length(), 4000)
            self.assertLessEqual(view.total_children_count, 40)
        text = json.dumps([v.to_components() for v in views], ensure_ascii=False)
        self.assertIn("joined from **TPCD²**", text)
        self.assertIn("left for **TPCD²**", text)
        self.assertIn("10 days in the club", text)
        self.assertIn("Sometime in the last 10 days", text)  # a gap between checks
        self.assertIn("(https://brawltools.net/player/J0)", text)

    def test_player_links_survive_any_name(self) -> None:
        def link(name: str) -> str:
            return player_link(name, "#J0").strip("\u2068\u2069").replace("https://brawltools.net/player/J0", "url")

        for name, expected in {
            "Amatheist": "[Amatheist](url)",
            "Lazarus \U0001f1ec\U0001f1ea🌟": "[Lazarus](url) \U0001f1ec\U0001f1ea🌟",  # an emoji inside breaks the link
            "𝘋𝘦𝘪𝘷𝘪𝘯𝘻⚓": "[𝘋𝘦𝘪𝘷𝘪𝘯𝘻](url)⚓",
            "🧸 𝔞𝔰𝔦 ✌️": "🧸 [𝔞𝔰𝔦](url) ✌️",
            "a🌟b": "[a](url)🌟[b](url)",
            "TW|Ori": "[TW|Ori](url)",  # a backslash would show up in the link
            "<c3>[x]</c>": "[［x］](url)",
            "x_y": "[x_y](url)",
            "_x_y": "\\_[x_y](url)",
            "||x||": "\\|\\|[x](url)\\|\\|",
            ":cat:": ":[cat](url):",
            "1️⃣": "1️⃣ [#J0](url)",
            "❤️‍🩹": "❤️‍🩹 [#J0](url)",
            "ㅤ": "ㅤ [#J0](url)",
            "www.a.b": "www.a.b [#J0](url)",
        }.items():
            self.assertEqual(link(name), expected)
        event = ClubEvent(A, "join", "#J0", "Lazarus 🌟", trophies=1)
        text = json.dumps([v.to_components() for v in log_views(ClubChanges(A, [event], 0, 1), None, {}, {}, icons())],
                          ensure_ascii=False)
        self.assertIn("**\u2068[Lazarus](https://brawltools.net/player/J0) 🌟\u2069** joined", text)

    def test_colour_follows_what_happened(self) -> None:
        def accent(*kinds: str) -> int:
            change = ClubChanges(A, [ClubEvent(A, k, "#X", "x", old="member", new="senior") for k in kinds], 0, 1)
            return log_views(change, None, {}, {}, icons())[0].children[0].accent_colour

        self.assertEqual(accent("join"), JOINED)
        self.assertEqual(accent("leave", "leave"), LEFT)
        self.assertNotIn(accent("join", "leave"), (JOINED, LEFT))


class PostingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "bot.db")
        await self.db.connect()
        self.channel = SimpleNamespace(send=mock.AsyncMock())
        overview = SimpleNamespace(summaries=lambda: [], ranked_map=lambda: {}, icons=icons())
        self.bot = SimpleNamespace(
            db=self.db,
            get_cog=lambda name: overview,
            get_partial_messageable=lambda cid, guild_id=None: self.channel,
        )
        self.cog = ClubLogs(self.bot)
        self.change = ClubChanges(A, [ClubEvent(A, "join", "#X", "x")], 0, 1)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.temp_dir.cleanup()

    async def test_posts_only_where_configured(self) -> None:
        await self.cog.on_club_changes([self.change])  # nothing set up
        await self.db.kv_set(KV_KEY, json.dumps({"guild_id": 1, "channels": {B: 5}}))
        await self.cog.on_club_changes([self.change])  # a different club
        self.channel.send.assert_not_awaited()
        await self.db.kv_set(KV_KEY, json.dumps({"guild_id": 1, "channels": {A: 5}}))
        await self.cog.on_club_changes([self.change])
        self.channel.send.assert_awaited_once()

    async def test_deleted_channel_is_dropped(self) -> None:
        await self.db.kv_set(KV_KEY, json.dumps({"guild_id": 1, "channels": {A: 5, B: 6}}))
        gone = discord.NotFound(SimpleNamespace(status=404, reason="x"), "gone")
        self.channel.send.side_effect = gone
        await self.cog.on_club_changes([self.change])
        self.assertEqual(json.loads(await self.db.kv_get(KV_KEY))["channels"], {B: 6})


if __name__ == "__main__":
    unittest.main()
