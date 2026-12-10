from __future__ import annotations

import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord
from PIL import Image

from bot import levels as lv
from bot.cogs import levels as cog_mod
from bot.cogs.levels import PAGE_SIZE, LeaderboardView, Levels, PageButton
from bot.db import Database
from bot.rank_card import RankCard, _font, drawable, render_rank_card

GUILD = lv.TPCD_GUILD_ID
AMARI_REWARD_XP = {1: 35, 3: 115, 5: 355, 7: 755, 10: 1655, 15: 3955, 20: 7255, 25: 11555}


def row(uid: int, xp: int, weekly: int = 0) -> dict:
    return {"user_id": uid, "xp": xp, "weekly_xp": weekly}


class CurveTests(unittest.TestCase):
    def test_matches_amari(self) -> None:
        for level, xp in AMARI_REWARD_XP.items():  # from TPCD's level roles post
            self.assertEqual(lv.xp_for_level(level), xp)
        self.assertEqual(lv.xp_for_level(0), 0)
        self.assertEqual(lv.xp_for_level(33), 20515)  # Amari's card: 19478 / 20515 at level 32
        self.assertEqual(lv.level_for_xp(19478), 32)

    def test_levels_flip_exactly_at_the_threshold(self) -> None:
        for level in range(1, 300):
            need = lv.xp_for_level(level)
            self.assertEqual(lv.level_for_xp(need), level)
            self.assertEqual(lv.level_for_xp(need - 1), level - 1)
        self.assertEqual(lv.level_for_xp(0), 0)

    def test_rewards_stack(self) -> None:
        self.assertEqual(lv.reward_roles(0), [])
        self.assertEqual(lv.reward_roles(4), [lv.REWARD_ROLES[1], lv.REWARD_ROLES[3]])
        self.assertEqual(len(lv.reward_roles(99)), 8)
        self.assertEqual(lv.top_reward(12), lv.REWARD_ROLES[10])
        self.assertIsNone(lv.top_reward(0))
        self.assertEqual(lv.next_reward(10), (15, lv.REWARD_ROLES[15]))
        self.assertIsNone(lv.next_reward(25))

    def test_parse_amari(self) -> None:
        got = lv.parse_amari([
            {"id": "11", "username": "a", "exp": 19478, "level": 32, "weeklyExp": 7},
            {"id": "12", "username": "b", "exp": 40, "level": 9},  # level disagrees
            {"id": "x", "exp": 1},
            {"id": "13", "exp": -5},
            {"username": "no id"},
            {"id": "11", "username": "a2", "exp": 19500, "level": 32, "weeklyExp": 9},  # newer row wins
        ])
        self.assertEqual(sorted(got.rows), [(11, 19500, 9, "a2"), (12, 40, 0, "b")])
        self.assertEqual((got.skipped, got.level_mismatches), (3, 1))

    def test_ranked(self) -> None:
        rows = [row(1, 50), row(2, 900), row(3, 0), row(4, 900), row(5, 70)]
        got = [r["user_id"] for r in lv.ranked(rows, present={1, 2, 3, 4})]
        self.assertEqual(got, [2, 4, 1])  # 5 left the server, 3 has no XP, ties by id


class RankCardTests(unittest.TestCase):
    def card(self, **kw) -> RankCard:
        base = dict(name="Ryuo", avatar=None, level=32, xp=19478, level_start=lv.xp_for_level(32),
                    level_end=lv.xp_for_level(33), server_rank=1, weekly_rank=2, weekly_xp=7)
        return RankCard(**{**base, **kw})

    def test_renders_png(self) -> None:
        buf = BytesIO()
        Image.new("RGB", (64, 64), (200, 10, 10)).save(buf, "PNG")
        for card in (self.card(avatar=buf.getvalue(), role_name="• Celestial²⁵"),
                     self.card(avatar=b"not an image", name="x" * 200, server_rank=None, weekly_rank=None),
                     self.card(level=0, xp=0, level_start=0, level_end=35)):
            img = Image.open(render_rank_card(card))
            self.assertEqual((img.format, img.size), ("PNG", (1100, 300)))

    def test_names_keep_what_the_font_can_draw(self) -> None:
        font = _font(40, bold=True)
        self.assertEqual(drawable("龍 Ryuo Raiden 神", font), "Ryuo Raiden")
        self.assertEqual(drawable("𝑬𝒙𝒆𝒄", font), "Exec")
        self.assertEqual(drawable("🔥🔥", font), "?")
        self.assertEqual(drawable("TPCD³ | N1X", font), "TPCD³ | N1X")


def member(uid: int, *, bot: bool = False, roles: tuple[int, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(id=uid, bot=bot, name=f"user{uid}", mention=f"<@{uid}>")


class FakeMember(discord.Member):
    """Just enough of a Member for isinstance checks and role handling."""

    def __init__(self, uid: int, guild, roles=()) -> None:  # noqa: no super().__init__
        self._uid, self._guild, self._role_ids = uid, guild, set(roles)
        self.added: list[list[int]] = []

    id = property(lambda self: self._uid)
    bot = property(lambda self: False)
    name = property(lambda self: f"user{self._uid}")
    display_name = property(lambda self: f"Player_{self._uid}")
    mention = property(lambda self: f"<@{self._uid}>")
    display_avatar = property(lambda self: SimpleNamespace(url="https://cdn.example/a.png"))
    guild = property(lambda self: self._guild)

    def __str__(self) -> str:
        return self.name

    def get_role(self, rid):
        return SimpleNamespace(id=rid) if rid in self._role_ids else None

    async def add_roles(self, *roles, reason=None):
        self.added.append([r.id for r in roles])
        self._role_ids |= {r.id for r in roles}


class CogSetup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "bot.db")
        await self.db.connect()
        self.cog = Levels(SimpleNamespace(db=self.db))
        self.channel = SimpleNamespace(send=mock.AsyncMock())
        self.levels_channel = SimpleNamespace(send=mock.AsyncMock())
        self.guild = SimpleNamespace(
            id=GUILD, get_role=lambda rid: SimpleNamespace(id=rid, colour=discord.Colour(0x900000)),
            get_channel=lambda cid: self.levels_channel if cid == 42 else None,
        )
        self.clock = 1000.0
        clock = SimpleNamespace(monotonic=lambda: self.clock, time=lambda: 0.0)
        patcher = mock.patch.object(cog_mod, "time", clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.temp_dir.cleanup()

    def message(self, author, guild=None, kind=discord.MessageType.default, webhook=None):
        return SimpleNamespace(guild=guild or self.guild, author=author, webhook_id=webhook, type=kind,
                               channel=self.channel)

    async def xp(self, uid: int) -> int:
        r = await self.db.get_xp(uid)
        return r["xp"] if r else 0


class CogTests(CogSetup):
    async def test_one_xp_per_cooldown(self) -> None:
        author = member(1)
        await self.cog.on_message(self.message(author))
        self.clock += 7.9
        await self.cog.on_message(self.message(author))  # still cooling down
        self.clock += 0.1
        await self.cog.on_message(self.message(author))
        self.assertEqual(await self.xp(1), 2)
        self.assertEqual((await self.db.get_xp(1))["weekly_xp"], 2)

    async def test_ignored_messages(self) -> None:
        other = SimpleNamespace(id=123)
        for msg in (self.message(member(2, bot=True)), self.message(member(3), guild=other),
                    self.message(member(4), webhook=99),
                    self.message(member(5), kind=discord.MessageType.pins_add)):
            await self.cog.on_message(msg)
        self.assertEqual(await self.db.xp_count(), 0)
        await self.cog.on_message(SimpleNamespace(guild=None, author=member(6)))  # DM
        self.assertEqual(await self.db.xp_count(), 0)

    async def test_level_up_gives_missing_stacked_roles(self) -> None:
        await self.db.import_xp([(7, lv.xp_for_level(3) - 1, 0, "x")], 0)
        m = FakeMember(7, self.guild, roles=[lv.REWARD_ROLES[1]])
        await self.cog.on_message(self.message(m))  # reaches level 3
        self.assertEqual(m.added, [[lv.REWARD_ROLES[3]]])
        self.clock += 10
        await self.cog.on_message(self.message(m))  # no level up, nothing to do
        self.assertEqual(len(m.added), 1)

    async def test_failed_role_update_backs_off(self) -> None:
        m = FakeMember(8, self.guild)
        m.add_roles = mock.AsyncMock(side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no"))
        await self.cog.give_rewards(m, 5)
        await self.cog.give_rewards(m, 5)
        self.assertEqual(m.add_roles.await_count, 1)
        self.clock += cog_mod.ROLE_RETRY
        await self.cog.give_rewards(m, 5)
        self.assertEqual(m.add_roles.await_count, 2)

    async def test_import_replaces_and_reports(self) -> None:
        await self.db.add_xp(1, 1, "x", 0)
        await self.db.add_xp(2, 5, "y", 0)
        entries = [{"id": "1", "username": "a", "exp": 500, "level": 5, "weeklyExp": 3},
                   {"id": "9", "username": "gone", "exp": 40, "level": 1, "weeklyExp": 0}]
        interaction = SimpleNamespace(
            guild_id=GUILD, guild=SimpleNamespace(members=[member(1), member(2)]),
            response=SimpleNamespace(defer=mock.AsyncMock()), followup=SimpleNamespace(send=mock.AsyncMock()),
        )
        with mock.patch.object(cog_mod, "fetch_amari", mock.AsyncMock(return_value=entries)):
            await Levels.xp_import.callback(self.cog, interaction)
        self.assertEqual([await self.xp(u) for u in (1, 2, 9)], [500, 5, 40])  # 2 isn't on Amari, kept
        text = interaction.followup.send.await_args.args[0]
        self.assertIn("**2** members", text)
        self.assertIn("1 of them have left", text)

    async def test_import_failure_changes_nothing(self) -> None:
        await self.db.add_xp(1, 3, "x", 0)
        interaction = SimpleNamespace(
            guild_id=GUILD, response=SimpleNamespace(defer=mock.AsyncMock()),
            followup=SimpleNamespace(send=mock.AsyncMock()),
        )
        with mock.patch.object(cog_mod, "fetch_amari", mock.AsyncMock(side_effect=ValueError("bad"))):
            await Levels.xp_import.callback(self.cog, interaction)
        self.assertEqual(await self.xp(1), 3)
        self.assertIn("nothing was changed", interaction.followup.send.await_args.args[0])


def walk(view) -> list:
    return list(view.walk_children())


def text_of(view) -> str:
    return "\n".join(i.content for i in walk(view) if isinstance(i, discord.ui.TextDisplay))


class LeaderboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.guild = SimpleNamespace(name="TPCD", icon=None)
        self.board = [row(i, 100_000 - i) for i in range(1, 46)]  # 45 people, 5 pages

    def view(self, viewer: int, page: int | str) -> LeaderboardView:
        cog = Levels(SimpleNamespace())
        return cog.leaderboard_view(self.guild, self.board, SimpleNamespace(id=viewer), page)

    def buttons(self, view) -> list[discord.ui.Button]:
        items = [i.item if isinstance(i, discord.ui.DynamicItem) else i for i in walk(view)]
        return [i for i in items if isinstance(i, discord.ui.Button)]

    def test_first_page(self) -> None:
        v = self.view(2, 0)
        text = text_of(v)
        self.assertIn("🥇 <@1>", text)
        self.assertIn("🥈 <@2>  (you)", text)
        self.assertIn("**#10** <@10>", text)
        self.assertNotIn("<@11>", text)
        self.assertIn("You're **#2**", text)
        prev, at, nxt, me = self.buttons(v)
        self.assertEqual((prev.disabled, at.label, nxt.disabled, me.disabled), (True, "1 / 5", False, True))
        self.assertEqual(len({b.custom_id for b in self.buttons(v)}), 4)

    def test_find_me_and_clamping(self) -> None:
        self.assertIn("**#33** <@33>  (you)", text_of(self.view(33, "me")))
        last = self.view(1, 99)
        self.assertIn("<@45>", text_of(last))
        self.assertTrue(self.buttons(last)[2].disabled)
        stranger = self.view(999, 0)
        self.assertIn("haven't earned any XP", text_of(stranger))
        self.assertEqual(len(self.buttons(stranger)), 3)

    def test_fits_discord_limits(self) -> None:
        v = self.view(1, 0)
        self.assertLessEqual(len(walk(v)), 40)
        self.assertLess(len(text_of(v)), 4000)

    def test_empty_board(self) -> None:
        self.board = []
        v = self.view(1, 0)
        self.assertIn("Nobody has earned XP yet", text_of(v))
        self.assertEqual(self.buttons(v)[1].label, "1 / 1")

    def test_buttons_survive_restarts(self) -> None:
        for b in self.buttons(self.view(2, 2)):
            if b.custom_id != "tpcd:lb:at":
                m = PageButton.__discord_ui_compiled_template__.fullmatch(b.custom_id)
                self.assertIsNotNone(m, b.custom_id)
                self.assertEqual(m["owner"], "2")


class LevelUpTests(CogSetup):
    async def level_up(self, uid: int, level: int):
        await self.db.import_xp([(uid, lv.xp_for_level(level) - 1, 0, "x")], 0)
        m = FakeMember(uid, self.guild)
        self.clock += 100
        await self.cog.on_message(self.message(m))
        return m

    async def test_off_by_default(self) -> None:
        await self.level_up(1, 3)
        self.channel.send.assert_not_awaited()

    async def test_posts_where_they_chat_and_pings_only_them(self) -> None:
        self.cog.announce = {"where": "here"}
        await self.level_up(2, 4)
        kwargs = self.channel.send.await_args.kwargs
        self.assertEqual([u.id for u in kwargs["allowed_mentions"].users], [2])
        self.assertFalse(kwargs["allowed_mentions"].roles)
        text = text_of(kwargs["view"])
        self.assertIn("### Player\\_2 leveled up!", text)
        self.assertIn("Congrats <@2>, you have now reached **Level 4**!", text)
        self.assertIn(f"Next reward: <@&{lv.REWARD_ROLES[5]}> at level 5, 140 XP to go", text)

    async def test_reward_levels_use_tpcd_texts_in_one_channel(self) -> None:
        self.cog.announce = {"where": "channel", "channel": 42}
        await self.level_up(3, 10)
        self.channel.send.assert_not_awaited()
        view = self.levels_channel.send.await_args.kwargs["view"]
        text = text_of(view)
        self.assertIn(f"You've hit **Level 10** and earned the title <@&{lv.REWARD_ROLES[10]}>.", text)
        self.assertIn(f"<#{lv.LEVELS_CHANNEL}>", text)
        self.assertNotIn("Next reward", text)
        self.assertEqual(view.children[0].accent_colour, 0x900000)

    async def test_channel_gone_or_failing_is_quiet(self) -> None:
        self.cog.announce = {"where": "channel", "channel": 7}  # deleted
        await self.level_up(4, 2)
        self.channel.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no")
        self.cog.announce = {"where": "here"}
        await self.level_up(5, 2)  # logged, not raised
        self.assertEqual(await self.xp(5), lv.xp_for_level(2))

    def test_last_reward_has_no_next(self) -> None:
        view = cog_mod.LevelUpView(FakeMember(9, self.guild), 26, lv.xp_for_level(26))
        self.assertNotIn("Next reward", text_of(view))

    def test_messages_follow_the_copy_rules(self) -> None:
        self.assertEqual(sorted(lv.REWARD_MESSAGES), sorted(lv.REWARD_ROLES))
        for level, msg in lv.REWARD_MESSAGES.items():
            self.assertNotIn(chr(0x2014), msg)  # no em dashes
            self.assertIn("{user}", msg)
            self.assertIn("{reward}", msg)
            self.assertIn(f"**Level {level}**", msg)


class AmariPagingTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def pages(ids: list[int], size: int = 2):
        def page(n: int) -> dict:
            return {"data": [{"id": str(i), "exp": 100 - i} for i in ids[(n - 1) * size:n * size]],
                    "total_count": len(ids)}
        return page

    async def test_reads_every_page(self) -> None:
        calls = []
        page = self.pages([1, 2, 3, 4, 5])

        async def get(n):
            calls.append(n)
            return page(n)

        rows = await cog_mod.collect_amari(get, pause=0)
        self.assertEqual([r["id"] for r in rows], ["1", "2", "3", "4", "5"])
        self.assertEqual(calls, [1, 2, 3])

    async def test_goes_again_when_pages_shift(self) -> None:
        before, after = self.pages([1, 2, 3, 4, 5]), self.pages([5, 1, 2, 3, 4])  # 5 jumped to the top
        passes = {"n": 0}

        async def get(n):
            if n == 1:
                passes["n"] += 1
            # first pass: page 1 before the jump, the rest after it, so 5 is missed and 2 repeats
            return before(n) if passes["n"] == 1 and n == 1 else after(n)

        rows = await cog_mod.collect_amari(get, pause=0)
        self.assertEqual(passes["n"], 2)
        self.assertEqual(sorted(r["id"] for r in rows), ["1", "2", "3", "4", "5"])

    async def test_bad_response(self) -> None:
        async def get(n):
            return {"error": "nope"}

        with self.assertRaises(ValueError):
            await cog_mod.collect_amari(get, pause=0)


class FlipTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_flips_others_get_their_own_copy(self) -> None:
        cog = Levels(SimpleNamespace())
        cog.board = mock.AsyncMock(return_value=[row(i, 1000 - i) for i in range(1, 30)])
        guild = SimpleNamespace(name="TPCD", icon=None)
        response = SimpleNamespace(edit_message=mock.AsyncMock(), send_message=mock.AsyncMock())
        await cog.flip(SimpleNamespace(guild=guild, user=SimpleNamespace(id=5), response=response), 5, 1)
        response.edit_message.assert_awaited_once()
        response.send_message.assert_not_awaited()
        await cog.flip(SimpleNamespace(guild=guild, user=SimpleNamespace(id=6), response=response), 5, 1)
        self.assertTrue(response.send_message.await_args.kwargs["ephemeral"])


if __name__ == "__main__":
    unittest.main()
