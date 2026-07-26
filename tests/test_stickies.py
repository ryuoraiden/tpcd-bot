from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bot.cogs.stickies import is_sticky_activity, normalize_content, should_repost
from bot.db import Database


class StickyThresholdTests(unittest.TestCase):
    def test_either_enabled_threshold_reposts(self) -> None:
        self.assertTrue(should_repost(5, 2, 5, 15))
        self.assertTrue(should_repost(1, 15, 5, 15))
        self.assertFalse(should_repost(4, 14.9, 5, 15))

    def test_zero_disables_a_threshold(self) -> None:
        self.assertFalse(should_repost(999, 14, 0, 15))
        self.assertTrue(should_repost(1, 15, 0, 15))


class StickyActivityTests(unittest.TestCase):
    @staticmethod
    def message(
        author_id: int, *, guild: object | None = object(), webhook_id: int | None = None
    ) -> SimpleNamespace:
        return SimpleNamespace(
            guild=guild,
            webhook_id=webhook_id,
            author=SimpleNamespace(id=author_id),
        )

    def test_other_bot_messages_count_as_activity(self) -> None:
        self.assertTrue(is_sticky_activity(self.message(2), bot_user_id=1))

    def test_own_messages_are_ignored_to_prevent_repost_loops(self) -> None:
        self.assertFalse(is_sticky_activity(self.message(1), bot_user_id=1))

    def test_dm_and_webhook_messages_are_ignored(self) -> None:
        self.assertFalse(is_sticky_activity(self.message(2, guild=None), bot_user_id=1))
        self.assertFalse(is_sticky_activity(self.message(2, webhook_id=99), bot_user_id=1))


class NormalizeContentTests(unittest.TestCase):
    def test_literal_escapes_become_real_characters(self) -> None:
        self.assertEqual(normalize_content("a\\nb\\nc"), "a\nb\nc")
        self.assertEqual(normalize_content("a\\r\\nb"), "a\nb")
        self.assertEqual(normalize_content("a\\tb"), "a\tb")

    def test_plain_text_is_untouched(self) -> None:
        self.assertEqual(normalize_content("no escapes here"), "no escapes here")


class StickyDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.temp_dir.name) / "bot.db")
        await self.db.connect()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.temp_dir.cleanup()

    async def test_all_sticky_channel_ids(self) -> None:
        self.assertEqual(await self.db.all_sticky_channel_ids(), set())
        await self.db.upsert_sticky(
            guild_id=1,
            channel_id=2,
            content="hi",
            style="plain",
            image_url=None,
            every_messages=5,
            after_seconds=15,
            last_message_id=3,
            last_posted_at=100.0,
            created_by=4,
        )
        self.assertEqual(await self.db.all_sticky_channel_ids(), {2})
        await self.db.delete_sticky(2)
        self.assertEqual(await self.db.all_sticky_channel_ids(), set())

    async def test_sticky_lifecycle_and_persistence(self) -> None:
        await self.db.upsert_sticky(
            guild_id=1,
            channel_id=2,
            content="Read the rules",
            style="embed",
            image_url="https://example.com/rules.png",
            every_messages=5,
            after_seconds=15,
            last_message_id=3,
            last_posted_at=100.0,
            created_by=4,
        )
        row = await self.db.get_sticky(2)
        self.assertEqual(row["content"], "Read the rules")
        self.assertEqual(row["active"], 1)

        await self.db.set_sticky_message_count(2, 4)
        await self.db.mark_sticky_posted(2, 9, 200.0)
        row = await self.db.get_sticky(2)
        self.assertEqual((row["message_count"], row["last_message_id"]), (0, 9))

        await self.db.set_sticky_active(2, False)
        self.assertEqual((await self.db.get_sticky(2))["active"], 0)
        self.assertEqual(await self.db.delete_sticky(2), 1)
        self.assertIsNone(await self.db.get_sticky(2))

    async def test_image_file_persists(self) -> None:
        await self.db.upsert_sticky(
            guild_id=1,
            channel_id=2,
            content="see pic",
            style="embed",
            image_url=None,
            image_file="2.png",
            every_messages=5,
            after_seconds=15,
            last_message_id=3,
            last_posted_at=100.0,
            created_by=4,
        )
        self.assertEqual((await self.db.get_sticky(2))["image_file"], "2.png")
        # Replacing with no image clears it.
        await self.db.upsert_sticky(
            guild_id=1,
            channel_id=2,
            content="no pic",
            style="plain",
            image_url=None,
            every_messages=5,
            after_seconds=15,
            last_message_id=9,
            last_posted_at=200.0,
            created_by=4,
        )
        self.assertIsNone((await self.db.get_sticky(2))["image_file"])

    async def test_list_is_scoped_to_guild(self) -> None:
        for guild_id, channel_id in ((1, 10), (2, 20)):
            await self.db.upsert_sticky(
                guild_id=guild_id,
                channel_id=channel_id,
                content="sticky",
                style="plain",
                image_url=None,
                every_messages=5,
                after_seconds=15,
                last_message_id=channel_id + 1,
                last_posted_at=100.0,
                created_by=4,
            )
        self.assertEqual(
            [row["channel_id"] for row in await self.db.list_stickies(1)],
            [10],
        )


if __name__ == "__main__":
    unittest.main()
