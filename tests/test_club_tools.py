"""/blacklist and /club inactive, unlinked and history."""
from __future__ import annotations

import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bot.accounts import Account
from bot.brawltools import ApiError
from bot.clubs import ClubChanges, ClubEvent, days_idle, report_day
from bot.cogs import blacklist as bl
from bot.cogs.blacklist import Blacklist
from bot.cogs.club_overview import ClubOverview
from bot.cogs.club_tools import ClubTools, fit
from bot.config import config
from bot.db import Database
from tests.test_boards import C1, C2, member, snaps, text_of

TODAY = date(2027, 1, 2)


class IdleTests(unittest.TestCase):
    def test_days_idle(self) -> None:
        h = lambda *n: [((TODAY - timedelta(days=len(n) - 1 - i)).isoformat(), v) for i, v in enumerate(n)]
        self.assertIsNone(days_idle([], 5, TODAY))
        self.assertEqual(days_idle(h(1, 2, 2, 2), 2, TODAY), (3, True))  # played on the first of the four days
        self.assertEqual(days_idle(h(1, 2, 2, 2), 3, TODAY), (0, True))  # and today
        self.assertEqual(days_idle(h(2, 2, 2), 2, TODAY), (2, False))  # never seen playing
        self.assertEqual(days_idle(h(5, 4, 4), 4, TODAY), (2, True))  # losing trophies is playing too


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "c.db")
        await self.db.connect()
        self.people = [member("#2PP", 100, "JAI"), member("#8YY", 200, "Bea")]
        self.api = SimpleNamespace(player=mock.AsyncMock(return_value={"name": "Bea"}))
        clubs = SimpleNamespace(snapshots=lambda: snaps(self.people), api=self.api,
                                summaries=lambda: [SimpleNamespace(tag=C1, name="TPCD"), SimpleNamespace(tag=C2, name="TPCD²")])
        self.links = {"#2PP": Account(tag="#2PP", user_id=1, name="JAI")}
        self.channel = SimpleNamespace(id=5, mention="#staff", send=mock.AsyncMock(),
                                       permissions_for=lambda who: SimpleNamespace(view_channel=False))
        cogs = {"ClubOverview": clubs, "Verification": SimpleNamespace(links=self.links)}
        self.bot = SimpleNamespace(db=self.db, get_cog=cogs.get, get_channel=lambda i: self.channel if i == 5 else None)
        cogs["ClubTools"] = self.tools = ClubTools(self.bot)
        self.cog = Blacklist(self.bot)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    def interaction(self, user: int = 1, staff: bool = True) -> SimpleNamespace:
        return SimpleNamespace(user=SimpleNamespace(id=config.owner_id if staff else user), guild=SimpleNamespace(default_role=object()),
                               response=SimpleNamespace(send_message=mock.AsyncMock(), defer=mock.AsyncMock()),
                               followup=SimpleNamespace(send=mock.AsyncMock()))

    @staticmethod
    def reply(i: SimpleNamespace) -> str:
        call = i.followup.send.await_args or i.response.send_message.await_args
        assert call.kwargs["ephemeral"]
        return text_of(call.kwargs["view"]) if "view" in call.kwargs else call.args[0]


class BlacklistTests(Base):
    async def add(self, tag: str = "#8YY", reason: str = "Toxic in <@&1> chat") -> str:
        i = self.interaction()
        await Blacklist.add.callback(self.cog, i, tag, reason)
        return self.reply(i)

    async def alerts(self, role: int | None = None) -> None:
        r = SimpleNamespace(id=role, mention=f"<@&{role}>") if role else None
        await Blacklist.alerts.callback(self.cog, self.interaction(), self.channel, r)

    async def test_add_list_remove(self) -> None:
        text = await self.add()
        self.assertIn("They're in **TPCD** right now", text)
        self.assertIn("/blacklist alerts", text)
        i = self.interaction()
        await Blacklist.list_.callback(self.cog, i)
        self.assertIn("Blacklist (1)", self.reply(i))
        self.assertIn("⚠️ in TPCD", self.reply(i))
        for words in ("Removed", "isn't on"):
            i = self.interaction()
            await Blacklist.remove.callback(self.cog, i, "8yy")
            self.assertIn(words, self.reply(i))

    async def test_add_problems(self) -> None:
        self.assertIn("player tag", await self.add("hello!"))
        self.api.player.side_effect = ApiError("x", 404)
        self.assertIn("No player has", await self.add())
        self.assertEqual(await self.db.blacklist(), {})
        self.api.player.side_effect = ApiError("x", 500)  # an outage doesn't stop staff
        self.assertIn("is on the blacklist", await self.add())

    async def test_alert_when_they_join(self) -> None:
        await self.add()
        changes = [ClubChanges(C2, [ClubEvent(C2, "join", "#8YY", "New name"), ClubEvent(C2, "join", "#2PP", "JAI"),
                                    ClubEvent(C2, "leave", "#8YY", "New name")], 0, 1)]
        await self.cog.on_club_changes(changes)
        self.channel.send.assert_not_awaited()  # no channel picked yet
        await self.alerts(77)
        await self.cog.on_club_changes(changes)
        self.channel.send.assert_awaited_once()
        sent = self.channel.send.await_args.kwargs
        text = text_of(sent["view"])
        for part in ("Just joined **TPCD²**", "New name", "Toxic in", "<@&77>"):
            self.assertIn(part, text)
        allowed = sent["allowed_mentions"]
        self.assertEqual(([r.id for r in allowed.roles], allowed.users, allowed.everyone), ([77], False, False))

    async def test_alert_when_they_link(self) -> None:
        await self.add()
        await self.alerts()
        someone = SimpleNamespace(mention="<@9>")
        await self.cog.on_account_linked(someone, Account(tag="#2PP", user_id=9))
        self.channel.send.assert_not_awaited()
        await self.cog.on_account_linked(someone, Account(tag="#8YY", user_id=9, name="Bea"))
        self.assertIn("Linked to <@9>", text_of(self.channel.send.await_args.kwargs["view"]))
        self.assertFalse(self.channel.send.await_args.kwargs["allowed_mentions"].roles)

    async def test_names_are_only_suggested_to_staff(self) -> None:
        await self.add()
        self.assertEqual([c.value for c in await self.cog._listed(self.interaction(), "be")], ["#8YY"])
        self.assertEqual(await self.cog._listed(self.interaction(staff=False), ""), [])

    async def test_public_channel_warning_and_off(self) -> None:
        self.channel.permissions_for = lambda who: SimpleNamespace(view_channel=True)
        i = self.interaction()
        await Blacklist.alerts.callback(self.cog, i, self.channel, None)
        self.assertIn("Everyone can see that channel", self.reply(i))
        await Blacklist.alerts.callback(self.cog, self.interaction(), None, None)
        self.assertEqual(await self.cog._where(), {})

    async def test_a_long_list_fits(self) -> None:
        for n in range(60):
            await self.db.blacklist_add(f"#{n}", "N" * 15, "r" * 300, 1, n)
        i = self.interaction()
        await Blacklist.list_.callback(self.cog, i)
        self.assertIn("more", self.reply(i))
        self.assertLessEqual(i.response.send_message.await_args.kwargs["view"].content_length(), 4000)


class ToolTests(Base):
    async def test_inactive(self) -> None:
        today = report_day(time.time(), config.tz)
        for back in range(8):
            day = (today - timedelta(days=back)).isoformat()
            await self.db.save_member_trophies(day, [("#2PP", C1, 100 if back < 6 else 90), ("#8YY", C1, 200 - back)])
        i = self.interaction()
        await self.tools.inactive(i, 5, None)
        text = self.reply(i)
        self.assertIn("(1 of 2)", text)
        self.assertIn("6 days", text)
        self.assertIn("<@1>", text)
        self.assertNotIn("Bea", text)
        await self.tools.inactive(i := self.interaction(), 7, C1)
        self.assertIn("Everyone has been playing", self.reply(i))
        await self.tools.inactive(i := self.interaction(), 7, "nope")
        self.assertIn("Pick a club", self.reply(i))

    async def test_unlinked(self) -> None:
        await self.tools.unlinked(i := self.interaction(), None)
        text = self.reply(i)
        self.assertIn("(1 of 2)", text)
        self.assertIn("**TPCD**\u20031 of 2", text)
        await self.tools.unlinked(i := self.interaction(), C1)
        self.assertIn("in TPCD (1 of 2)", self.reply(i))
        self.assertIn("Bea", self.reply(i))
        self.assertNotIn("JAI", self.reply(i))
        self.links["#8YY"] = Account(tag="#8YY", user_id=2)
        await self.tools.unlinked(i := self.interaction(), C1)
        self.assertIn("Everyone is linked", self.reply(i))

    async def test_history(self) -> None:
        await self.db.add_club_events([
            ({"club": C1, "kind": "join", "player": "#8YY", "name": "Bea", "other_club": ""}, 100),
            ({"club": C1, "kind": "role", "player": "#8YY", "name": "Bea", "old": "member", "new": "vicepresident"}, 200),
            ({"club": C1, "kind": "leave", "player": "#8YY", "name": "Bea", "other_club": C2}, 300),
            ({"club": C2, "kind": "join", "player": "#8YY", "name": "Bea", "other_club": C1}, 300)])
        await self.db.blacklist_add("#8YY", "Bea", "Toxic", 1, 5)
        await self.tools.history(i := self.interaction(), "#8YY")
        text = self.reply(i)
        for part in ("Member in **TPCD**", "⚠️ Blacklisted: Toxic", "<t:100:d>\u2003Joined **TPCD**", "Member to Vice President in **TPCD**",
                     "Left **TPCD** for **TPCD²**", "Joined **TPCD²** from **TPCD**", "2 times"):
            self.assertIn(part, text)
        for player, words in (("#999", "never in our clubs"), ("???", "Pick a member")):
            await self.tools.history(i := self.interaction(), player)
            self.assertIn(words, self.reply(i))
        self.assertEqual([c.value for c in self.tools.player_choices("be")], ["#8YY"])

    async def test_big_clubs_fit(self) -> None:
        self.people[:] = [member(f"#P{n}", n, "W" * 15) for n in range(210)]
        await self.tools.unlinked(i := self.interaction(), C1)
        self.assertIn("more", self.reply(i))
        self.assertLessEqual(i.response.send_message.await_args.kwargs["view"].content_length(), 4000)
        self.assertEqual(fit(["a", "b"]), "a\nb")

    async def test_commands_reach_the_tools(self) -> None:
        cog = ClubOverview(self.bot)
        for name in ("inactive", "unlinked", "history"):
            with mock.patch.object(ClubTools, name, mock.AsyncMock()) as run:
                await getattr(ClubOverview, name).callback(cog, self.interaction(), *(["#8YY"] if name == "history" else []))
                run.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
