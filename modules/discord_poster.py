# modules/discord_poster.py

import logging
import discord
from discord.ext import commands # For commands.Context
from typing import Sequence

from config import LIVE_UPDATE_EDIT_WINDOW_MESSAGES

logger = logging.getLogger(__name__)

_DISCORD_CONTENT_LIMIT = 1900


def _split_content(content: str, max_len: int = _DISCORD_CONTENT_LIMIT) -> list[str]:
    """
    Split message content into chunks that fit Discord limits.
    Prefer line-boundary splits; fall back to hard splitting long lines.
    """
    if not content:
        return [content]
    if len(content) <= max_len:
        return [content]

    chunks: list[str] = []
    current = ""

    for line in content.splitlines(keepends=True):
        if len(line) > max_len:
            if current:
                chunks.append(current)
                current = ""
            start = 0
            while start < len(line):
                chunks.append(line[start:start + max_len])
                start += max_len
            continue

        if len(current) + len(line) <= max_len:
            current += line
        else:
            if current:
                chunks.append(current)
            current = line

    if current:
        chunks.append(current)

    return chunks if chunks else [content[:max_len]]


async def _find_recent_message(
    channel: discord.TextChannel,
    message_id: int,
    limit: int,
) -> discord.Message | None:
    """Return message_id only when it is within the latest limit channel messages."""
    if limit <= 0:
        return None

    async for message in channel.history(limit=limit):
        if message.id == message_id:
            return message
    return None


async def upsert_live_message(
    bot: discord.Client,
    channel_id: int,
    message_id: int | None,
    content: str,
) -> discord.Message | None:
    """
    Upsert a live match message.
    Edit only if message_id is still within the latest configured channel messages;
    otherwise send a new message so buried live updates become visible again.
    """
    if not content:
        logger.warning("DiscordPoster: upsert_live_message called with empty content.")
        return None

    channel = bot.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        logger.error(f"DiscordPoster: Channel ID {channel_id} did not yield a valid TextChannel for live upsert.")
        return None

    try:
        if message_id is not None:
            try:
                existing = await _find_recent_message(channel, message_id, LIVE_UPDATE_EDIT_WINDOW_MESSAGES)
            except discord.Forbidden:
                logger.warning(
                    f"DiscordPoster: Cannot read recent channel history in #{channel.name}; sending new live message.",
                    exc_info=True,
                )
                existing = None
            except Exception:
                logger.warning(
                    f"DiscordPoster: Failed to inspect recent channel history in #{channel.name}; "
                    "sending new live message.",
                    exc_info=True,
                )
                existing = None

            if existing is not None:
                try:
                    await existing.edit(content=content, suppress=True)
                except discord.NotFound:
                    logger.warning(
                        f"DiscordPoster: Live message {message_id} disappeared before edit in #{channel.name}; "
                        "sending new message.",
                        exc_info=True,
                    )
                except discord.Forbidden:
                    raise
                except discord.HTTPException as e:
                    if getattr(e, "status", None) == 404:
                        logger.warning(
                            f"DiscordPoster: Live message {message_id} was unavailable during edit in #{channel.name}; "
                            "sending new message.",
                            exc_info=True,
                        )
                    else:
                        raise
                else:
                    logger.info(f"DiscordPoster: Edited live message {message_id} in #{channel.name}")
                    return existing

            logger.info(
                f"DiscordPoster: Live message {message_id} is not within the last "
                f"{LIVE_UPDATE_EDIT_WINDOW_MESSAGES} messages in #{channel.name}; sending new message."
            )

        created = await channel.send(content=content, suppress_embeds=True)
        logger.info(f"DiscordPoster: Created new live message {created.id} in #{channel.name}")
        return created
    except discord.Forbidden:
        logger.error(f"DiscordPoster: Missing permissions to upsert live message in #{channel.name}.", exc_info=True)
    except Exception as e:
        logger.error(f"DiscordPoster: Failed to upsert live message in #{channel.name}: {e}", exc_info=True)

    return None


async def post_new_general_message(
    bot: discord.Client,
    channel_id: int,
    content: str | None = None,
    embed: discord.Embed | None = None,
    attachments: Sequence[discord.File] | None = None
) -> discord.Message | None:
    """
    Sends a new message to the specified channel.
    Used for FT results or other announcements that should always be new.
    """
    if not content and not embed and (not attachments or len(attachments) == 0):
        logger.warning("DiscordPoster: post_new_general_message called with no content, embed, or attachments.")
        return None

    channel = bot.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        logger.error(f"DiscordPoster: Channel ID {channel_id} did not yield a valid TextChannel for new general message.")
        return None

    current_attachments = attachments or []
    try:
        logger.info(f"DiscordPoster: Sending new general message to #{channel.name}")

        content_chunks = _split_content(content) if content else [None]
        new_message = None
        for idx, chunk in enumerate(content_chunks):
            include_payloads = idx == 0
            new_message = await channel.send(
                content=chunk,
                embed=embed if include_payloads else None,
                files=current_attachments if include_payloads else None,
                suppress_embeds=True,
            )
        return new_message
    except discord.Forbidden:
        logger.error(f"DiscordPoster: Missing permissions to send general message in #{channel.name}.", exc_info=True)
    except Exception as e:
        logger.error(f"DiscordPoster: Failed to send new general message in #{channel.name}: {e}", exc_info=True)

    return None


async def edit_general_message(
    bot: discord.Client,
    channel_id: int,
    message_id: int | None,
    content: str,
) -> discord.Message | None:
    """
    Edit an existing general bot message by ID.
    Missing/deleted messages are not replaced here to preserve exactly-once announcements.
    """
    if message_id is None or not content:
        logger.warning("DiscordPoster: edit_general_message called with missing message_id or content.")
        return None

    channel = bot.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        logger.error(f"DiscordPoster: Channel ID {channel_id} did not yield a valid TextChannel for message edit.")
        return None

    try:
        if hasattr(channel, "fetch_message"):
            message = await channel.fetch_message(message_id)
        else:
            message = await _find_recent_message(channel, message_id, LIVE_UPDATE_EDIT_WINDOW_MESSAGES)
        if message is None:
            logger.warning(
                f"DiscordPoster: General message {message_id} was not found in #{channel.name}; not reposting."
            )
            return None
        await message.edit(content=content, suppress=True)
        logger.info(f"DiscordPoster: Edited general message {message_id} in #{channel.name}")
        return message
    except discord.NotFound:
        logger.warning(
            f"DiscordPoster: General message {message_id} was deleted or unavailable in #{channel.name}; not reposting.",
            exc_info=True,
        )
    except discord.Forbidden:
        logger.error(f"DiscordPoster: Missing permissions to edit general message in #{channel.name}.", exc_info=True)
    except discord.HTTPException as e:
        if getattr(e, "status", None) == 404:
            logger.warning(
                f"DiscordPoster: General message {message_id} was unavailable in #{channel.name}; not reposting.",
                exc_info=True,
            )
        else:
            logger.error(
                f"DiscordPoster: Failed to edit general message {message_id} in #{channel.name}: {e}",
                exc_info=True,
            )
    except Exception as e:
        logger.error(
            f"DiscordPoster: Failed to edit general message {message_id} in #{channel.name}: {e}",
            exc_info=True,
        )

    return None


MAX_EMBEDS_PER_MESSAGE = 10
MAX_EMBED_CHARS_PER_MESSAGE = 5800  # Discord allows 6000 across all embeds of one message


def chunk_embeds(embeds: Sequence[discord.Embed]) -> list[list[discord.Embed]]:
    """Split embeds into messages within Discord's per-message limits."""
    chunks: list[list[discord.Embed]] = [[]]
    size = 0
    for embed in embeds:
        n = len(embed)
        if chunks[-1] and (len(chunks[-1]) >= MAX_EMBEDS_PER_MESSAGE or size + n > MAX_EMBED_CHARS_PER_MESSAGE):
            chunks.append([])
            size = 0
        chunks[-1].append(embed)
        size += n
    return chunks


async def post_new_message_to_context(
    ctx: commands.Context,
    content: str | None = None,
    embed: discord.Embed | None = None,
    attachments: Sequence[discord.File] | None = None,
    embeds: Sequence[discord.Embed] | None = None,
) -> discord.Message | None:
    """
    Sends a new message in response to a command context.
    Used by cogs. With `embeds`, sends them (split across messages if needed)
    with `content` on the first message; link previews stay suppressed otherwise.
    """
    if embeds:
        command_name = ctx.command.name if ctx.command else "unknown command"
        try:
            logger.info(f"DiscordPoster: Sending embed reply for command '{command_name}' in #{ctx.channel.name}")
            new_message = None
            for idx, chunk in enumerate(chunk_embeds(embeds)):
                new_message = await ctx.send(
                    content=content if idx == 0 else None,
                    embeds=chunk,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            return new_message
        except discord.Forbidden:
            logger.error(f"DiscordPoster: Missing permissions to send embed reply for '{command_name}' in #{ctx.channel.name}.", exc_info=True)
        except Exception as e:
            logger.error(f"DiscordPoster: Failed to send embed reply for '{command_name}': {e}", exc_info=True)
        return None

    if not content and not embed and (not attachments or len(attachments) == 0):
        logger.warning("DiscordPoster: post_new_message_to_context called with no content, embed, or attachments.")
        return None

    current_attachments = attachments or []
    command_name = ctx.command.name if ctx.command else "unknown command"
    try:
        logger.info(f"DiscordPoster: Sending new message via context for command '{command_name}' in #{ctx.channel.name}")
        content_chunks = _split_content(content) if content else [None]
        new_message = None
        for idx, chunk in enumerate(content_chunks):
            include_payloads = idx == 0
            new_message = await ctx.send(
                content=chunk,
                embed=embed if include_payloads else None,
                files=current_attachments if include_payloads else None,
                suppress_embeds=True,
            )
        return new_message
    except discord.Forbidden:
        logger.error(f"DiscordPoster: Missing permissions to send message via context for command '{command_name}' in #{ctx.channel.name}.", exc_info=True)
    except Exception as e:
        logger.error(f"DiscordPoster: Failed to send new message via context for command '{command_name}': {e}", exc_info=True)

    return None


async def upsert_embed_message(
    bot: discord.Client,
    channel_id: int,
    message_id: int | None,
    embeds: list[discord.Embed],
    *,
    bump: bool = False,
    content: str | None = None,
) -> int | None:
    """
    Create or update a live display message made of embeds; return its message ID.

    The message is edited in place. With bump=True (a goal happened) and the
    message no longer among the latest LIVE_UPDATE_EDIT_WINDOW_MESSAGES channel
    messages, the old message is deleted and a new one is sent at the bottom.
    A message that has disappeared is replaced by a new one.
    """
    if not embeds:
        logger.warning("DiscordPoster: upsert_embed_message called with no embeds.")
        return None

    channel = bot.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        logger.error(f"DiscordPoster: Channel ID {channel_id} did not yield a valid TextChannel for live display.")
        return None

    no_mentions = discord.AllowedMentions.none()
    try:
        if message_id is not None and bump:
            try:
                recent = await _find_recent_message(channel, message_id, LIVE_UPDATE_EDIT_WINDOW_MESSAGES)
            except Exception:
                logger.warning("DiscordPoster: Could not inspect channel history before bump.", exc_info=True)
                recent = None
            if recent is None:
                try:
                    await channel.get_partial_message(message_id).delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    logger.warning(f"DiscordPoster: Could not delete live display {message_id} before bump.", exc_info=True)
                message_id = None
                logger.info(f"DiscordPoster: Bumping live display to the bottom of #{channel.name}.")

        if message_id is not None:
            try:
                await channel.get_partial_message(message_id).edit(content=content, embeds=embeds, allowed_mentions=no_mentions)
                logger.info(f"DiscordPoster: Edited live display {message_id} in #{channel.name}")
                return message_id
            except discord.NotFound:
                logger.warning(f"DiscordPoster: Live display {message_id} disappeared in #{channel.name}; sending new.")

        created = await channel.send(content=content, embeds=embeds, allowed_mentions=no_mentions)
        logger.info(f"DiscordPoster: Created live display {created.id} in #{channel.name}")
        return created.id
    except discord.Forbidden:
        logger.error(f"DiscordPoster: Missing permissions for live display in #{channel.name}.", exc_info=True)
    except Exception as e:
        logger.error(f"DiscordPoster: Failed to upsert live display in #{channel.name}: {e}", exc_info=True)
    return None
