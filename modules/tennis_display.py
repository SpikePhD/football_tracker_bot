# modules/tennis_display.py
"""
Tennis as embeds (used in live_display_mode "embeds").

A live match gets one card that is edited as the score moves; at the end the same
card turns into the result. !tennis uses the same cards plus compact lists.
"""

from __future__ import annotations

import discord

from config import TRACKED_TENNIS_PLAYERS
from utils.tennis_lifecycle import tennis_final_result_reason
from utils.time_utils import bot_now, to_bot_tz

LIVE_COLOR = 0x2ECC71
FINAL_COLOR = 0x7F8C8D
LIST_COLOR = 0x2ECC71
NAME_WIDTH = 20
_SUPERSCRIPT = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")


def _tracked(name: str | None) -> bool:
    lowered = (name or "").lower()
    return any(player.lower() in lowered for player in TRACKED_TENNIS_PLAYERS)


def _bold_tracked(name: str | None) -> str:
    name = name or "?"
    return f"**{name}**" if _tracked(name) else name


def _context(match: dict) -> str:
    return " · ".join(part for part in (match.get("tour"), match.get("event_name"), match.get("round")) if part)


def _cell(games, tiebreak) -> str:
    text = str(games)
    if tiebreak is not None:
        text += str(tiebreak).translate(_SUPERSCRIPT)
    return text


def score_table(match: dict) -> str:
    """Set-by-set scores, one row per player, in a code block so the columns line up."""
    sets = [s for s in (match.get("sets") or []) if s.get("a") is not None and s.get("b") is not None]
    if not sets:
        return ""
    rows = []
    for side, name in (("a", match.get("player_a")), ("b", match.get("player_b"))):
        mark = "✓ " if match.get("winner") and match.get("winner") == name else "  "
        cells = "".join(f"{_cell(s[side], s.get(side + '_tb')):<4}" for s in sets)
        rows.append(f"{mark}{(name or '?')[:NAME_WIDTH]:<{NAME_WIDTH}} {cells}".rstrip())
    return "```\n" + "\n".join(rows) + "\n```"


def _sets_inline(match: dict) -> str:
    parts = []
    for s in match.get("sets") or []:
        if s.get("a") is None or s.get("b") is None:
            continue
        part = f"{s['a']}-{s['b']}"
        tiebreak = s.get("a_tb") if s.get("a_tb") is not None else s.get("b_tb")
        if tiebreak is not None:
            part += f"({tiebreak})"
        parts.append(part)
    return " ".join(parts)


def tennis_card(match: dict) -> discord.Embed:
    final = match.get("status", {}).get("short") == "FT"
    status = match.get("status", {}) or {}
    embed = discord.Embed(
        title=f"{match.get('player_a')} v {match.get('player_b')}",
        color=FINAL_COLOR if final else LIVE_COLOR,
    )
    embed.set_author(name=f"🎾 {_context(match)}")
    lines = []
    table = score_table(match)
    if table:
        lines.append(table)
    if final:
        winner = match.get("winner")
        result = f"🏆 **{winner}** wins" if winner else "**Finished**"
        reason = tennis_final_result_reason(match)
        lines.append(f"{result} · {reason}" if reason else result)
        embed.set_footer(text="Final")
    else:
        detail = status.get("detail") or status.get("description") or "In progress"
        lines.append(f"**🟢 LIVE** · {detail}")
        embed.set_footer(text=f"Updated {bot_now():%H:%M}")
    embed.description = "\n".join(lines)
    return embed


def completed_sets(match: dict) -> int:
    """Sets started so far; when it grows, the previous set has just finished."""
    return len([s for s in (match.get("sets") or []) if s.get("a") is not None])


def _when(match: dict, fmt: str) -> str:
    try:
        return to_bot_tz(match["start_time"]).strftime(fmt)
    except Exception:
        return "TBD"


def upcoming_embed(matches: list[dict], days: int) -> discord.Embed | None:
    if not matches:
        return None
    lines = [
        f"**{_when(m, '%a %d · %H:%M')}** {_bold_tracked(m.get('player_a'))} v {_bold_tracked(m.get('player_b'))}"
        f"\n-# {_context(m)}"
        for m in matches
    ]
    return discord.Embed(title=f"Upcoming · next {days} days", description="\n".join(lines)[:4000], color=LIST_COLOR)


def finished_embed(matches: list[dict]) -> discord.Embed | None:
    if not matches:
        return None
    lines = []
    for m in matches:
        winner = m.get("winner")
        loser = m.get("player_b") if winner == m.get("player_a") else m.get("player_a")
        head = f"🏆 {_bold_tracked(winner)} d. {_bold_tracked(loser)}" if winner else f"{m.get('player_a')} v {m.get('player_b')}"
        tail = " · ".join(part for part in (_sets_inline(m), tennis_final_result_reason(m)) if part)
        lines.append(f"{head}{' · ' + tail if tail else ''}\n-# {_context(m)}")
    return discord.Embed(title="Finished today", description="\n".join(lines)[:4000], color=FINAL_COLOR)


def tennis_command_embeds(live: list[dict], upcoming: list[dict], finished: list[dict], days: int) -> list[discord.Embed]:
    embeds = [tennis_card(m) for m in live]
    for extra in (upcoming_embed(upcoming, days), finished_embed(finished)):
        if extra:
            embeds.append(extra)
    return embeds
