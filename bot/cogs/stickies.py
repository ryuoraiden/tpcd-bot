"""Persistent bottom-of-channel messages, inspired by StickyBot.

The sticky is re-posted after either the configured number of new messages or
the configured amount of time has elapsed (checked when a new message arrives).
Only message metadata is used, so Discord's privileged Message Content intent
is not required.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger(__name__)


def should_repost(
    message_count: int,
    elapsed_seconds: float,
    every_messages: int,
    after_seconds: int,
) -> bool:
    """Return whether either enabled repost threshold has been reached."""
    by_count = every_messages > 0 and message_count >= every_messages
    by_time = after_seconds > 0 and elapsed_seconds >= after_seconds
    return by_count or by_time


def is_sticky_activity(message: discord.Message, bot_user_id: int | None) -> bool:
    """Return whether a message should count toward a sticky repost.

    Other bots are valid channel activity. Only this bot's own posts are
    excluded, which prevents a sticky repost from recursively triggering
    another repost.
    """
    return (
        message.guild is not None
        and message.webhook_id is None
        and message.author.id != bot_user_id
    )


def _valid_image_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def normalize_content(value: str) -> str:
    """Turn typed escapes into real characters.

    Slash-command text boxes can't hold real line breaks, so people type a
    literal ``\\n`` to mean "new line". Convert those (and ``\\t``) so the
    sticky renders the way it was written.
    """
    return value.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t")


def _build_embed(content: str, image_url: str | None, attachment_name: str | None) -> discord.Embed:
    embed = discord.Embed(description=content, color=0xF2B84B)
    if attachment_name:
        embed.set_image(url=f"attachment://{attachment_name}")
    elif image_url:
        embed.set_image(url=image_url)
    return embed


async def _send_sticky(channel, row, image_dir: Path | None) -> discord.Message:
    """Post the sticky, re-attaching its saved image on every repost.

    Uploaded images can't be referenced by URL (Discord's signed attachment
    URLs expire), so the bytes are kept on disk and sent fresh each time.
    """
    kwargs = {"allowed_mentions": discord.AllowedMentions.none()}
    attachment_name = None
    image_file = row["image_file"]
    if image_file and image_dir is not None:
        path = image_dir / image_file
        if path.exists():
            kwargs["file"] = discord.File(path, filename=image_file)
            attachment_name = image_file
    if row["style"] == "embed":
        embed = _build_embed(row["content"], row["image_url"], attachment_name)
        return await channel.send(embed=embed, **kwargs)
    return await channel.send(row["content"], **kwargs)


async def _delete_message(channel, message_id: int | None) -> None:
    if not message_id:
        return
    try:
        message = channel.get_partial_message(message_id)
        await message.delete()
    except (discord.NotFound, discord.Forbidden):
        pass
    except discord.HTTPException:
        log.warning("Could not delete old sticky message %s", message_id, exc_info=True)


class Stickies(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Channels that have a sticky row; keeps on_message from paying a DB
        # query (and a Lock allocation) for every message server-wide.
        self._sticky_channels: set[int] = set()
        # Uploaded sticky images live next to the DB and survive restarts.
        self._image_dir: Path = self.bot.db.path.parent / "stickies"

    async def cog_load(self) -> None:
        self._sticky_channels = await self.bot.db.all_sticky_channel_ids()
        self._image_dir.mkdir(parents=True, exist_ok=True)

    def _remove_image_file(self, image_file: str | None) -> None:
        if not image_file:
            return
        try:
            (self._image_dir / image_file).unlink(missing_ok=True)
        except OSError:
            log.warning("Could not delete sticky image %s", image_file, exc_info=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        bot_user_id = self.bot.user.id if self.bot.user is not None else None
        if not is_sticky_activity(message, bot_user_id):
            return
        if message.channel.id not in self._sticky_channels:
            return

        async with self._locks[message.channel.id]:
            row = await self.bot.db.get_sticky(message.channel.id)
            if row is None or not row["active"]:
                return

            count = row["message_count"] + 1
            elapsed = max(0.0, time.time() - row["last_posted_at"])
            if not should_repost(count, elapsed, row["every_messages"], row["after_seconds"]):
                await self.bot.db.set_sticky_message_count(message.channel.id, count)
                return

            try:
                posted = await _send_sticky(message.channel, row, self._image_dir)
            except (discord.Forbidden, discord.HTTPException):
                log.warning("Could not repost sticky in channel %s", message.channel.id, exc_info=True)
                await self.bot.db.set_sticky_message_count(message.channel.id, count)
                return

            await self.bot.db.mark_sticky_posted(message.channel.id, posted.id, time.time())
            await _delete_message(message.channel, row["last_message_id"])

    @app_commands.command(name="stick", description="Keep a message at the bottom of this channel.")
    @app_commands.describe(
        message="Text to keep visible. Type \\n for a line break; mentions show but never re-ping",
        style="Post as plain text or an embed",
        image="Upload or paste an image to show (embed style only)",
        image_url="Or link an image by URL instead of uploading (embed style only)",
        every_messages="Repost after this many messages; 0 disables this trigger",
        after_seconds="Repost on the next message after this many seconds; 0 disables",
    )
    @app_commands.checks.has_permissions(manage_messages=True)
    async def stick(
        self,
        interaction: discord.Interaction,
        message: app_commands.Range[str, 1, 1900],
        style: Literal["plain", "embed"] = "plain",
        image: discord.Attachment | None = None,
        image_url: str | None = None,
        every_messages: app_commands.Range[int, 0, 50] = 5,
        after_seconds: app_commands.Range[int, 0, 3600] = 15,
    ) -> None:
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message("Use this command in a server channel.", ephemeral=True)
            return
        message = normalize_content(message)
        if every_messages == 0 and after_seconds == 0:
            await interaction.response.send_message(
                "Enable at least one trigger: messages or seconds.", ephemeral=True
            )
            return
        if image is not None and image_url:
            await interaction.response.send_message(
                "Pick one: upload an image **or** give a link, not both.", ephemeral=True
            )
            return
        if (image is not None or image_url) and style != "embed":
            await interaction.response.send_message(
                "Images need **embed** style. Add `style:embed`.", ephemeral=True
            )
            return
        if image is not None and not (image.content_type or "").startswith("image/"):
            await interaction.response.send_message("That attachment isn't an image.", ephemeral=True)
            return
        if image_url and not _valid_image_url(image_url):
            await interaction.response.send_message(
                "The image link needs to be a full `http://` or `https://` URL.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = interaction.channel

        # Persist the uploaded image so it can be re-attached on every repost.
        image_file = None
        if image is not None:
            suffix = Path(image.filename or "").suffix
            if not suffix:
                subtype = (image.content_type or "image/png").split("/")[-1].split(";")[0]
                suffix = "." + (subtype or "png")
            image_file = f"{channel.id}{suffix}"
            self._image_dir.mkdir(parents=True, exist_ok=True)
            (self._image_dir / image_file).write_bytes(await image.read())

        # Hold the channel lock so an in-flight on_message repost can't
        # interleave and orphan one of the sticky messages.
        async with self._locks[channel.id]:
            old = await self.bot.db.get_sticky(channel.id)
            preview = {
                "content": message,
                "style": style,
                "image_url": image_url,
                "image_file": image_file,
            }
            try:
                posted = await _send_sticky(channel, preview, self._image_dir)
            except discord.Forbidden:
                if image_file and (old is None or old["image_file"] != image_file):
                    self._remove_image_file(image_file)
                await interaction.followup.send(
                    "I need **View Channel**, **Send Messages**, and **Embed Links** here.",
                    ephemeral=True,
                )
                return
            except discord.HTTPException:
                if image_file and (old is None or old["image_file"] != image_file):
                    self._remove_image_file(image_file)
                await interaction.followup.send("Discord rejected the sticky message.", ephemeral=True)
                return

            await self.bot.db.upsert_sticky(
                guild_id=interaction.guild.id,
                channel_id=channel.id,
                content=message,
                style=style,
                image_url=image_url,
                image_file=image_file,
                every_messages=every_messages,
                after_seconds=after_seconds,
                last_message_id=posted.id,
                last_posted_at=time.time(),
                created_by=interaction.user.id,
            )
            self._sticky_channels.add(channel.id)
            if old:
                await _delete_message(channel, old["last_message_id"])
                if old["image_file"] and old["image_file"] != image_file:
                    self._remove_image_file(old["image_file"])
        await interaction.followup.send(
            f"✅ Sticky enabled: every **{every_messages or '—'}** messages or after "
            f"**{after_seconds or '—'}s**.",
            ephemeral=True,
        )

    @app_commands.command(name="stickstop", description="Pause this channel's sticky.")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def stickstop(self, interaction: discord.Interaction) -> None:
        changed = await self.bot.db.set_sticky_active(interaction.channel_id, False)
        text = "✅ Sticky paused. Use `/stickstart` to resume it." if changed else "This channel has no sticky."
        await interaction.response.send_message(text, ephemeral=True)

    @app_commands.command(name="stickstart", description="Resume this channel's paused sticky.")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def stickstart(self, interaction: discord.Interaction) -> None:
        row = await self.bot.db.get_sticky(interaction.channel_id)
        if row is None:
            await interaction.response.send_message("This channel has no saved sticky.", ephemeral=True)
            return
        await self.bot.db.set_sticky_active(interaction.channel_id, True)
        await interaction.response.send_message("✅ Sticky resumed.", ephemeral=True)

    @app_commands.command(name="stickremove", description="Delete this channel's sticky configuration.")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def stickremove(self, interaction: discord.Interaction) -> None:
        async with self._locks[interaction.channel_id]:
            row = await self.bot.db.get_sticky(interaction.channel_id)
            if row is None:
                await interaction.response.send_message("This channel has no sticky.", ephemeral=True)
                return
            await self.bot.db.delete_sticky(interaction.channel_id)
            self._sticky_channels.discard(interaction.channel_id)
            self._remove_image_file(row["image_file"])
            if interaction.channel:
                await _delete_message(interaction.channel, row["last_message_id"])
        await interaction.response.send_message("✅ Sticky removed completely.", ephemeral=True)

    @app_commands.command(name="stickies", description="List this server's sticky messages.")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def stickies(self, interaction: discord.Interaction) -> None:
        rows = await self.bot.db.list_stickies(interaction.guild_id)
        if not rows:
            await interaction.response.send_message("This server has no stickies.", ephemeral=True)
            return
        lines = []
        total = 0
        for row in rows[:25]:
            state = "active" if row["active"] else "paused"
            excerpt = discord.utils.escape_markdown(row["content"].replace("\n", " ")[:70])
            line = f"<#{row['channel_id']}> · **{state}** · {excerpt}"
            if total + len(line) + 1 > 1900:
                lines.append(f"…and {len(rows) - len(lines)} more.")
                break
            lines.append(line)
            total += len(line) + 1
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(name="stickspeed", description="View or change this channel's sticky speed.")
    @app_commands.describe(
        every_messages="Repost after this many messages; 0 disables",
        after_seconds="Repost on the next message after this many seconds; 0 disables",
    )
    @app_commands.checks.has_permissions(manage_messages=True)
    async def stickspeed(
        self,
        interaction: discord.Interaction,
        every_messages: app_commands.Range[int, 0, 50] | None = None,
        after_seconds: app_commands.Range[int, 0, 3600] | None = None,
    ) -> None:
        row = await self.bot.db.get_sticky(interaction.channel_id)
        if row is None:
            await interaction.response.send_message("Create a sticky here first with `/stick`.", ephemeral=True)
            return
        if every_messages is None and after_seconds is None:
            await interaction.response.send_message(
                f"Current speed: **{row['every_messages'] or '—'}** messages or "
                f"**{row['after_seconds'] or '—'}s**.",
                ephemeral=True,
            )
            return
        messages = row["every_messages"] if every_messages is None else every_messages
        seconds = row["after_seconds"] if after_seconds is None else after_seconds
        if messages == 0 and seconds == 0:
            await interaction.response.send_message("At least one trigger must stay enabled.", ephemeral=True)
            return
        await self.bot.db.set_sticky_speed(interaction.channel_id, messages, seconds)
        await interaction.response.send_message(
            f"✅ Speed set to **{messages or '—'}** messages or **{seconds or '—'}s**.",
            ephemeral=True,
        )

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            text = "You need the **Manage Messages** permission for sticky commands."
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
            return
        raise error


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Stickies(bot))
