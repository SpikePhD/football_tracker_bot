# modules/schedule_display.py
"""
The day's schedule as embeds (used in live_display_mode "embeds").

- A spotlight embed lists the day's spotlight-team matches first.
- Each competition gets one embed: a table in the same style as the live boards,
  with the kickoff time on the first row of each slot and spotlight rows in yellow.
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
from modules.discord_poster import chunk_embeds, upsert_embed_message
from modules.live_display import COMPETITION_COLORS, DEFAULT_COLOR, NAME_WIDTH
from utils.time_utils import bot_now, to_bot_tz

logger = logging.getLogger(__name__)

STATE_FILE = "schedule_message.json"
SPOTLIGHT_COLOR = 0xF1C40F
TENNIS_COLOR = 0x2ECC71
DESCRIPTION_LIMIT = 4000

_ANSI_SPOTLIGHT = "\u001b[1;33m"
_ANSI_LIVE = "\u001b[32m"
_ANSI_RESET = "\u001b[0m"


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


def _short(match: dict, side: str) -> str:
    team = match.get("teams", {}).get(side, {})
    name = team.get("short_name") or team.get("name") or side.title()
    return name if len(name) <= NAME_WIDTH else name[: NAME_WIDTH - 1] + "…"


def _spotlight_embed(fixtures: list[dict]) -> discord.Embed | None:
    spotlight = [m for m in fixtures if api_provider.is_spotlight_fixture(m)]
    if not spotlight:
        return None
    lines = []
    for match in sorted(spotlight, key=lambda m: m.get("fixture", {}).get("date") or "")[:30]:
        league = LEAGUE_NAME_MAP.get(match.get("league", {}).get("id"), "Football")
        label = _state_label(match)
        line = _match_line(match, bold_sides=api_provider.spotlight_sides(match))
        if label is None:
            line = f"`{_kickoff(match)}` {line}"
        lines.append(f"{line}\n-# {league}")
    return discord.Embed(title="⭐ Spotlight", description="\n".join(lines)[:DESCRIPTION_LIMIT], color=SPOTLIGHT_COLOR)


def _table_row(match: dict, time_cell: str, home_width: int) -> str:
    label = _state_label(match)
    home, away = _short(match, "home"), _short(match, "away")
    if label is None or label in ("PST", "CANC", "ABD"):
        cell, middle = time_cell, "v"
        suffix = f"  {label}" if label else ""
    else:
        cell, middle, suffix = label, _score(match), ""
    row_cell = f"{cell:<5}"
    if label not in (None, "FT", "PST", "CANC", "ABD"):
        row_cell = f"{_ANSI_LIVE}{row_cell}{_ANSI_RESET}"
    body = f"{home:<{home_width}} {middle:^3} {away}{suffix}"
    if api_provider.spotlight_sides(match):
        body = f"{_ANSI_SPOTLIGHT}{body} ⭐{_ANSI_RESET}"
    return f"{row_cell} {body}"


def _competition_embed(league_id, matches: list[dict]) -> discord.Embed:
    ordered = sorted(matches, key=lambda m: (m.get("fixture", {}).get("date") or "", _names(m)[0].casefold()))
    home_width = max(len(_short(m, "home")) for m in ordered)
    rows, previous_slot = [], None
    for match in ordered:
        slot = _kickoff(match)
        if previous_slot is not None and slot != previous_slot:
            rows.append("")
        rows.append(_table_row(match, slot if slot != previous_slot else "", home_width))
        previous_slot = slot
    while len("\n".join(rows)) > DESCRIPTION_LIMIT - 20:
        rows.pop()
    slots = list(dict.fromkeys(_kickoff(m) for m in ordered))
    count = len(matches)
    embed = discord.Embed(
        title=LEAGUE_NAME_MAP.get(league_id, f"League {league_id}"),
        description="```ansi\n" + "\n".join(rows) + "\n```",
        color=COMPETITION_COLORS.get(league_id, DEFAULT_COLOR),
    )
    embed.set_footer(text=f"{count} match{'' if count == 1 else 'es'} · " + " / ".join(slots))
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


def header_text(greeting: str, football_fixtures: list[dict] | None = None) -> str:
    header = f"{greeting}\n**{bot_now():%A %d %B}**"
    fixtures = football_fixtures or []
    if fixtures:
        competitions = len({m.get("league", {}).get("id") for m in fixtures})
        first = min((m.get("fixture", {}).get("date") or "" for m in fixtures), default="")
        first_kickoff = _kickoff({"fixture": {"date": first}}) if first else "TBD"
        header += (
            f"\n-# {len(fixtures)} match{'' if len(fixtures) == 1 else 'es'} in {competitions} "
            f"competition{'' if competitions == 1 else 's'} · first kick-off {first_kickoff}"
        )
    return header


async def post_schedule(bot, greeting: str, football_fixtures: list[dict], tennis_lines: list[str], *, refresh: bool) -> bool:
    """
    Post the day's schedule. With refresh=True (bot restart) today's existing
    schedule message is edited instead of posting a new one. Returns True on success.
    """
    today = bot_now().date().isoformat()
    state = storage.load(STATE_FILE, {})
    existing = state.get("message_ids") if refresh and state.get("date") == today else None
    content = state.get("content") if existing else header_text(greeting, football_fixtures)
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
