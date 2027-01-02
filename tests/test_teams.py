from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

from bot.accounts import Account
from bot.cogs import teams as mod
from bot.cogs.teams import PING_EVERY, TEAM_CHANNEL, TEAM_ROLE, Teams
from bot.db import Database
from tests.test_boards import text_of

ROOM = "https://link.brawlstars.com/invite/gameroom/en?tag=X1Y2Z3"


class TeamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.posts, self.edits = 0, []
        self.channel = SimpleNamespace(id=TEAM_CHANNEL, mention="#bs-chat", send=mock.AsyncMock(side_effect=self._posted),
                                       get_partial_message=lambda mid: SimpleNamespace(edit=mock.AsyncMock(
                                           side_effect=lambda **kw: self.edits.append((mid, text_of(kw["view"]))))))
        self.guild = SimpleNamespace(get_channel=lambda i: self.channel)
        links = [Account(tag="#2PP", user_id=1, name="JAI", trophies=90000, ranked=20)]
        verification = SimpleNamespace(of=lambda i: [a for a in links if a.user_id == i])
        self.bot = SimpleNamespace(db=self.db, get_cog=lambda n: verification, get_channel=lambda i: self.channel)
        self.cog = Teams(self.bot)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    async def _posted(self, *args, **kw):
        self.posts += 1
        return SimpleNamespace(id=100 + self.posts, jump_url="https://discord.com/x")

    def click(self, user: int, message: int = 101, mod_: bool = False) -> SimpleNamespace:
        return SimpleNamespace(
            user=SimpleNamespace(id=user, guild_permissions=discord.Permissions(manage_messages=mod_)), channel=self.channel, guild=self.guild,
            message=SimpleNamespace(id=message, to_reference=lambda **kw: None),
            response=SimpleNamespace(send_message=mock.AsyncMock(), edit_message=mock.AsyncMock(), defer=mock.AsyncMock()),
            followup=SimpleNamespace(send=mock.AsyncMock()))

    async def post(self, user: int = 1, **kw) -> SimpleNamespace:
        i = self.click(user)
        await Teams.team.callback(self.cog, i, **{"mode": "ranked", **kw})
        return i

    async def test_post_shows_the_host_and_pings_the_role(self) -> None:
        await self.post(note="Mythic+ *only*  please")
        sent = self.channel.send.await_args.kwargs
        text = text_of(sent["view"])
        for part in ("Looking for 2 teammates", "**Ranked**", "Mythic+ \\*only\\* please", "90,000", "best Masters", "3. Open spot", f"<@&{TEAM_ROLE}>"):
            self.assertIn(part, text)
        allowed = sent["allowed_mentions"]
        self.assertEqual(([r.id for r in allowed.roles], allowed.everyone, allowed.users), ([TEAM_ROLE], False, False))

    async def test_one_ping_every_12_hours(self) -> None:
        await self.post()
        i = await self.post()
        self.assertFalse(self.channel.send.await_args.kwargs["allowed_mentions"].roles)
        self.assertNotIn("<@&", text_of(self.channel.send.await_args.kwargs["view"]))
        self.assertIn("you can ping again", i.followup.send.await_args.args[0])
        self.assertIn("Team search closed", self.edits[0][1])  # the new post replaced the first
        self.assertEqual(list(self.cog.teams), ["102"])
        self.cog.pings["1"] -= PING_EVERY + 1
        await self.post()
        self.assertTrue(self.channel.send.await_args.kwargs["allowed_mentions"].roles)

    async def test_no_ping_when_not_wanted(self) -> None:
        i = await self.post(ping=False)
        self.assertEqual(self.cog.pings, {})
        self.assertNotIn("ping again", i.followup.send.await_args.args[0])

    async def test_links_and_fake_rooms_are_refused(self) -> None:
        for kw in ({"note": "join discord.gg/abc"}, {"note": "http://x.y"}, {"room": "https://evil.example/link.brawlstars.com"},
                   {"room": ROOM + " <@&1>"}):
            i = await self.post(**kw)
            self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
        self.channel.send.assert_not_awaited()

    async def test_joining_until_full(self) -> None:
        await self.post(room=ROOM)
        await self.cog.join(i := self.click(2))
        self.assertIn("Looking for 1 teammate\n", text_of(i.response.edit_message.await_args.kwargs["view"]))
        self.assertIn("1 spot left", self.channel.send.await_args.args[0])
        self.assertNotIn(ROOM, text_of(i.response.edit_message.await_args.kwargs["view"]))
        await self.cog.join(i := self.click(3))
        self.assertIn("Team is full", text_of(i.response.edit_message.await_args.kwargs["view"]))
        self.assertIn(ROOM, text_of(i.response.edit_message.await_args.kwargs["view"]))
        sent = self.channel.send.await_args
        self.assertIn(ROOM, sent.args[0])
        self.assertEqual({u.id for u in sent.kwargs["allowed_mentions"].users}, {1, 2, 3})
        self.assertFalse(sent.kwargs["allowed_mentions"].roles)
        await self.cog.join(i := self.click(4))
        self.assertIn("already full", i.response.send_message.await_args.args[0])

    async def test_leaving_and_coming_back_pings_nobody(self) -> None:
        await self.post()
        await self.cog.join(self.click(2))
        before = self.channel.send.await_count
        for _ in range(4):
            await self.cog.join(self.click(2))
        self.assertEqual(self.channel.send.await_count, before)
        self.assertEqual(self.cog.teams["101"]["joined"], [2])

    async def test_host_cannot_join_and_only_host_or_mods_close(self) -> None:
        await self.post()
        await self.cog.join(i := self.click(1))
        self.assertIn("own team", i.response.send_message.await_args.args[0])
        await self.cog.close(i := self.click(5))
        self.assertIn("Only the host", i.response.send_message.await_args.args[0])
        await self.cog.close(i := self.click(5, mod_=True))
        self.assertIn("closed", text_of(i.response.edit_message.await_args.kwargs["view"]))
        await self.cog.join(i := self.click(2))
        self.assertIn("is over", i.response.send_message.await_args.args[0])

    async def test_posts_survive_a_restart_and_run_out(self) -> None:
        await self.post(spots=1)
        await self.post(2, spots=1)
        await self.cog.join(self.click(3, 102))
        again = Teams(self.bot)
        again.teams = json.loads(await self.db.kv_get(mod.TEAMS_KEY))
        self.assertEqual(set(again.teams), {"101", "102"})
        await again.sweep.coro(again)
        self.assertEqual(self.edits, [])
        for t in again.teams.values():
            t["until"] = time.time() - 1
        await again.sweep.coro(again)
        self.assertEqual([("ended" in text, "is full" in text) for _, text in self.edits], [(True, False), (False, True)])
        self.assertEqual(json.loads(await self.db.kv_get(mod.TEAMS_KEY)), {})

    async def test_failed_post(self) -> None:
        self.channel.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no")
        i = await self.post()
        self.assertIn("couldn't post", i.followup.send.await_args.args[0])
        self.assertEqual((self.cog.teams, self.cog.pings), ({}, {}))


if __name__ == "__main__":
    unittest.main()
