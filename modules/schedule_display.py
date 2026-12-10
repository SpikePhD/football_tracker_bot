# modules/schedule_display.py
"""
The day's schedule as embeds (used in live_display_mode "embeds").

- A spotlight embed lists the day's spotlight-team matches first.
- Each competition gets one embed, with matches grouped by kickoff time.
- Tennis gets an embed only when there is tracked tennis today.

There is one schedule message per day: the morning post creates it, and a bot
restart refreshes that same message instead of posting the schedule again.
"""

from __future__ import annotations

import logging
from collections import defaultdict

import discord

from config import CHANNEL_ID, LEAGUE_NAME_MAP
from modules import api_provider, match_lifecycle, storage
from modules.discord_poster import upsert_embed_message
from modules.live_display import COMPETITION_COLORS, DEFAULT_COLOR
from utils.time_utils import bot_now, to_bot_tz

logger = logging.getLogger(__name__)

STATE_FILE = "schedule_message.json"
SPOTLIGHT_COLOR = 0xF1C40F
TENNIS_COLOR = 0x2ECC71
MAX_EMBEDS = 10
MAX_MESSAGE_CHARS = 5800  # Discord allows 6000 across all embeds of one message
DESCRIPTION_LIMIT = 4000


def _kickoff(match: dict) -> str:
    try:
        return to_bot_tz(match["fixture"]["date"]).strftime("%H:%M")
    except Exception:
        return "TBD"


def _names(match: dict) -> tuple[str, str]:
    teams = match.get("teams", {})
    return teams.get("home", {}).get("name", "Home"), teams.get("away", {}).get("name", "Away")


def _state_label(match: dict) -> str | None:
    """None before kickoff; otherwise the live minute or FT."""
    status = match_lifecycle.status_short(match)
    if status in (None, "NS", "TBD"):
        return None
    if match_lifecycle.is_ft(match):
        return "FT"
    if status in ("PST", "CANC", "ABD"):
        return status
    elapsed = match.get("fixture", {}).get("status", {}).get("elapsed")
    return "HT" if status == "HT" else f"{elapsed}'" if elapsed else status


def _score(match: dict) -> str:
    goals = match.get("goals") or {}
    return f"{goals.get('home') if goals.get('home') is not None else '?'}-{goals.get('away') if goals.get('away') is not None else '?'}"


def _match_line(match: dict, *, bold_sides: list[str]) -> str:
    home, away = _names(match)
    if "home" in bold_sides:
        home = f"**{home}**"
    if "away" in bold_sides:
        away = f"**{away}**"
    label = _state_label(match)
    if label is None:
        return f"{home} v {away}"
    if label in ("PST", "CANC", "ABD"):
        return f"{home} v {away} · {label}"
    icon = "" if label == "FT" else "🟢 "
    return f"{icon}`{label}` {home} {_score(match)} {away}"


def _spotlight_embed(fixtures: list[dict]) -> discord.Embed | None:
    spotlight = [m for m in fixtures if api_provider.is_spotlight_fixture(m)]
    if not spotlight:
        return None
    embed = discord.Embed(title="⭐ Spotlight", color=SPOTLIGHT_COLOR)
    for match in sorted(spotlight, key=lambda m: m.get("fixture", {}).get("date") or "")[:24]:
        league = LEAGUE_NAME_MAP.get(match.get("league", {}).get("id"), "Football")
        label = _state_label(match) or _kickoff(match)
        embed.add_field(
            name=f"{label} · {league}",
            value=_match_line(match, bold_sides=api_provider.spotlight_sides(match)).replace("🟢 ", ""),
            inline=True,
        )
    return embed


def _competition_embed(league_id, matches: list[dict]) -> discord.Embed:
    by_slot: dict[str, list[dict]] = defaultdict(list)
    for match in sorted(matches, key=lambda m: (m.get("fixture", {}).get("date") or "", _names(m)[0].casefold())):
        by_slot[_kickoff(match)].append(match)
    blocks = []
    for slot, slot_matches in by_slot.items():
        lines = [f"**{slot}**"]
        for match in slot_matches:
            sides = api_provider.spotlight_sides(match)
            line = _match_line(match, bold_sides=sides)
            lines.append(f"⭐ {line}" if sides else line)
        blocks.append("\n".join(lines))
    description = "\n\n".join(blocks)
    if len(description) > DESCRIPTION_LIMIT:
        description = description[: DESCRIPTION_LIMIT - 1] + "…"
    count = len(matches)
    embed = discord.Embed(
        title=LEAGUE_NAME_MAP.get(league_id, f"League {league_id}"),
        description=description,
        color=COMPETITION_COLORS.get(league_id, DEFAULT_COLOR),
    )
    embed.set_footer(text=f"{count} match" + ("" if count == 1 else "es"))
    return embed


def _tennis_embed(tennis_lines: list[str]) -> discord.Embed | None:
    if not tennis_lines:
        return None
    lines = [line[2:] if line.startswith("- ") else line for line in tennis_lines]
    return discord.Embed(title="🎾 Tennis", description="\n".join(lines)[:DESCRIPTION_LIMIT], color=TENNIS_COLOR)


def build_schedule_embeds(football_fixtures: list[dict], tennis_lines: list[str]) -> list[discord.Embed]:
    embeds = []
    spotlight = _spotlight_embed(football_fixtures)
    if spotlight:
        embeds.append(spotlight)
    by_league: dict = defaultdict(list)
    for match in football_fixtures:
        by_league[match.get("league", {}).get("id", 0)].append(match)
    for league_id in sorted(by_league, key=lambda lid: min(m.get("fixture", {}).get("date") or "" for m in by_league[lid])):
        embeds.append(_competition_embed(league_id, by_league[league_id]))
    tennis = _tennis_embed(tennis_lines)
    if tennis:
        embeds.append(tennis)
    if not embeds:
        embeds.append(discord.Embed(description="No tracked football or tennis today.", color=DEFAULT_COLOR))
    return embeds


def _embed_chars(embed: discord.Embed) -> int:
    return len(embed)


def chunk_embeds(embeds: list[discord.Embed]) -> list[list[discord.Embed]]:
    """Split embeds into messages within Discord's per-message limits."""
    chunks: list[list[discord.Embed]] = [[]]
    size = 0
    for embed in embeds:
        n = _embed_chars(embed)
        if chunks[-1] and (len(chunks[-1]) >= MAX_EMBEDS or size + n > MAX_MESSAGE_CHARS):
            chunks.append([])
            size = 0
        chunks[-1].append(embed)
        size += n
    return chunks


def header_text(greeting: str) -> str:
    return f"{greeting}\n**{bot_now():%A %d %B}**"


async def post_schedule(bot, greeting: str, football_fixtures: list[dict], tennis_lines: list[str], *, refresh: bool) -> bool:
    """
    Post the day's schedule. With refresh=True (bot restart) today's existing
    schedule message is edited instead of posting a new one. Returns True on success.
    """
    today = bot_now().date().isoformat()
    state = storage.load(STATE_FILE, {})
    existing = state.get("message_ids") if refresh and state.get("date") == today else None
    content = state.get("content") if existing else header_text(greeting)
    chunks = chunk_embeds(build_schedule_embeds(football_fixtures, tennis_lines))

    message_ids = []
    for index, chunk in enumerate(chunks):
        previous = existing[index] if existing and index < len(existing) else None
        message_id = await upsert_embed_message(
            bot, CHANNEL_ID, previous, chunk, content=content if index == 0 else None,
        )
        if message_id is None:
            logger.error("Could not post part %d of today's schedule.", index + 1)
            return False
        message_ids.append(message_id)
    for surplus in (existing or [])[len(chunks):]:
        await _delete_quietly(bot, surplus)

    storage.save(STATE_FILE, {"date": today, "message_ids": message_ids, "content": content})
    logger.info("%s today's schedule (%d message(s)).", "Refreshed" if existing else "Posted", len(message_ids))
    return True


async def _delete_quietly(bot, message_id: int) -> None:
    channel = bot.get_channel(CHANNEL_ID)
    try:
        await channel.get_partial_message(message_id).delete()
    except Exception:
        logger.warning("Could not delete surplus schedule message %s.", message_id, exc_info=True)
