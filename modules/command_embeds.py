# modules/command_embeds.py
"""Embed replies for fan-facing commands (used in live_display_mode "embeds")."""

from __future__ import annotations

from collections import defaultdict

import discord

from config import LEAGUE_NAME_MAP
from modules import api_provider, match_lifecycle
from modules.live_display import COMPETITION_COLORS, DEFAULT_COLOR
from utils.time_utils import to_bot_tz

DESCRIPTION_LIMIT = 4000


def _team(match: dict, side: str) -> dict:
    return match.get("teams", {}).get(side, {}) or {}


def _team_color(team: dict) -> int | None:
    raw = (team.get("color") or "").lstrip("#")
    if len(raw) == 6 and raw.lower() not in ("ffffff", "000000"):
        try:
            return int(raw, 16)
        except ValueError:
            return None
    return None


def _league_name(match: dict) -> str:
    league = match.get("league", {})
    return LEAGUE_NAME_MAP.get(league.get("id")) or league.get("name") or "Football"


def _fixture_line(match: dict) -> str:
    sides = api_provider.spotlight_sides(match)
    home, away = _team(match, "home").get("name", "Home"), _team(match, "away").get("name", "Away")
    home = f"**{home}**" if "home" in sides else home
    away = f"**{away}**" if "away" in sides else away
    try:
        time = to_bot_tz(match["fixture"]["date"]).strftime("%H:%M")
    except Exception:
        time = "TBD"
    return f"{'⭐ ' if sides else ''}`{time}` {home} v {away}"


def upcoming_embeds(fixtures: list[dict]) -> list[discord.Embed]:
    """One embed per local date; inside it, matches grouped by competition."""
    if not fixtures:
        return [discord.Embed(description="No upcoming tracked football fixtures in the display window.", color=DEFAULT_COLOR)]
    by_date: dict = defaultdict(list)
    for match in fixtures:
        kickoff = match_lifecycle.fixture_kickoff_utc(match)
        by_date[to_bot_tz(kickoff).date() if kickoff else None].append(match)

    embeds = []
    for day in sorted(by_date, key=lambda d: (d is None, d)):
        by_league: dict = defaultdict(list)
        for match in sorted(by_date[day], key=lambda m: m.get("fixture", {}).get("date") or ""):
            by_league[_league_name(match)].append(match)
        blocks = [
            f"**{league}**\n" + "\n".join(_fixture_line(m) for m in matches)
            for league, matches in by_league.items()
        ]
        description = "\n\n".join(blocks)
        if len(description) > DESCRIPTION_LIMIT:
            description = description[: DESCRIPTION_LIMIT - 1] + "…"
        count = len(by_date[day])
        embed = discord.Embed(
            title=day.strftime("%A %d %B") if day else "Date unknown",
            description=description,
            color=DEFAULT_COLOR,
        )
        embed.set_footer(text=f"{count} match" + ("" if count == 1 else "es"))
        embeds.append(embed)
    return embeds


def next_match_embed(match: dict, query: str) -> discord.Embed:
    home, away = _team(match, "home"), _team(match, "away")
    focus_id = match.get("query_team_id")
    query_lower = query.lower()
    if (focus_id and str(home.get("id")) == str(focus_id)) or (not focus_id and query_lower in (home.get("name") or "").lower()):
        focus, venue = home, "Home"
    elif (focus_id and str(away.get("id")) == str(focus_id)) or (not focus_id and query_lower in (away.get("name") or "").lower()):
        focus, venue = away, f"Away at {home.get('name', '?')}"
    else:
        focus, venue = None, None
    stadium = match.get("fixture", {}).get("venue")
    if stadium:
        venue = f"{venue} · {stadium}" if venue else stadium

    league_id = match.get("league", {}).get("id")
    embed = discord.Embed(
        title=f"{home.get('name', '?')} v {away.get('name', '?')}",
        color=_team_color(focus or {}) or COMPETITION_COLORS.get(league_id, DEFAULT_COLOR),
    )
    embed.set_author(name=f"Next match{' for ' + focus['name'] if focus else ''} · {_league_name(match)}")
    kickoff = to_bot_tz(match["fixture"]["date"])
    embed.add_field(name="Date", value=kickoff.strftime("%A %d %B %Y"), inline=True)
    embed.add_field(name="Kick-off", value=kickoff.strftime("%H:%M"), inline=True)
    if venue:
        embed.add_field(name="Venue", value=venue, inline=True)
    if focus and focus.get("logo"):
        embed.set_thumbnail(url=focus["logo"])
    return embed


def competitions_embed(
    competitions: list[str],
    spotlight: list[str],
    followed: list[str],
    warnings: list[str],
    notice: str | None = None,
) -> discord.Embed:
    embed = discord.Embed(title="What I'm tracking", color=DEFAULT_COLOR)
    if notice or warnings:
        embed.description = "\n".join(([notice] if notice else []) + [f"⚠️ {w}" for w in warnings])
    embed.add_field(name="Competitions · every match", value=", ".join(competitions) or "None", inline=False)
    embed.add_field(name="⭐ Spotlight teams · own card, every competition", value=", ".join(spotlight) or "None", inline=False)
    embed.add_field(name="Followed teams · every competition", value=", ".join(followed) or "None", inline=False)
    embed.set_footer(text="Other competitions show only matches involving followed teams. Friendlies are excluded.")
    return embed


def commands_embed(commands_with_help: list[tuple[str, list[str], str]]) -> discord.Embed:
    """commands_with_help: (name, aliases, help) for each command the user can run."""
    lines = []
    for name, aliases, help_text in commands_with_help:
        summary = (help_text or "No description.").strip().splitlines()[0]
        alias_text = f" · {', '.join('!' + a for a in aliases)}" if aliases else ""
        lines.append(f"`!{name}`{alias_text}\n-# {summary}")
    return discord.Embed(title="Commands", description="\n".join(lines)[:DESCRIPTION_LIMIT], color=DEFAULT_COLOR)
