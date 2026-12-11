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
DESCRIPTION_LIMIT = 4000
_SUPERSCRIPT = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_ANSI_TRACKED = "\u001b[1;33m"
_ANSI_STRONG = "\u001b[1;37m"
_ANSI_RESET = "\u001b[0m"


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


def _paint(text: str, code: str | None) -> str:
    return f"{code}{text}{_ANSI_RESET}" if code else text


def _played_sets(match: dict) -> list[dict]:
    return [s for s in (match.get("sets") or []) if s.get("a") is not None and s.get("b") is not None]


def _is_final(match: dict) -> bool:
    return (match.get("status") or {}).get("short") == "FT"


def score_table(match: dict) -> str:
    """
    Set-by-set scores, one row per player, in an ANSI code block so the columns
    line up. Tracked players are yellow, the winner is ticked, and each finished
    set's winning games are bright.
    """
    sets = _played_sets(match)
    if not sets:
        return ""
    final = _is_final(match)
    names = {side: (match.get(f"player_{side}") or "?")[:NAME_WIDTH] for side in ("a", "b")}
    width = max(len(name) for name in names.values())
    rows = []
    for side, other in (("a", "b"), ("b", "a")):
        full_name = match.get(f"player_{side}")
        won = bool(match.get("winner")) and match.get("winner") == full_name
        name_code = _ANSI_TRACKED if _tracked(full_name) else _ANSI_STRONG if won else None
        name = _paint(names[side], name_code) + " " * (width - len(names[side]))
        cells = []
        for index, set_score in enumerate(sets):
            text = _cell(set_score[side], set_score.get(f"{side}_tb"))
            finished_set = final or index < len(sets) - 1
            took_set = finished_set and set_score[side] > set_score[other]
            cells.append(_paint(text, _ANSI_STRONG if took_set else None) + " " * (3 - len(text)))
        mark = "✓" if won else " "
        rows.append(f"{mark} {name}  {''.join(cells)}".rstrip())
    return "```ansi\n" + "\n".join(rows) + "\n```"


def sets_inline(match: dict, *, winner_first: bool = False) -> str:
    """
    Compact set scores: "6-4 3-6 7-6⁵", the tiebreak showing the loser's points.
    Scores read from player A's side, or from the winner's side with winner_first.
    """
    first, second = "a", "b"
    if winner_first and match.get("winner") and match.get("winner") == match.get("player_b"):
        first, second = "b", "a"
    parts = []
    for s in _played_sets(match):
        part = f"{s[first]}-{s[second]}"
        tiebreaks = [t for t in (s.get(f"{first}_tb"), s.get(f"{second}_tb")) if t is not None]
        if tiebreaks:
            part += str(min(int(t) for t in tiebreaks)).translate(_SUPERSCRIPT)
        parts.append(part)
    return " ".join(parts)


def _status_detail(match: dict) -> str:
    status = match.get("status", {}) or {}
    return status.get("detail") or status.get("short_detail") or status.get("description") or "In progress"


def tennis_card(match: dict) -> discord.Embed:
    final = _is_final(match)
    embed = discord.Embed(
        title=f"{match.get('player_a')} v {match.get('player_b')}",
        color=FINAL_COLOR if final else LIVE_COLOR,
    )
    embed.set_author(name=f"🎾 {_context(match)}" if _context(match) else "🎾 Tennis")
    if final:
        winner = match.get("winner")
        headline = f"🏆 **{winner}** wins" if winner else "**Finished**"
        reason = tennis_final_result_reason(match)
        if reason:
            headline += f" · {reason}"
        embed.set_footer(text="Final")
    else:
        headline = f"🟢 **Live** · {_status_detail(match)}"
        embed.set_footer(text=f"Updated {bot_now():%H:%M}")
    table = score_table(match)
    embed.description = headline + (f"\n{table}" if table else "")
    return embed


def completed_sets(match: dict) -> int:
    """Sets started so far; when it grows, the previous set has just finished."""
    return len([s for s in (match.get("sets") or []) if s.get("a") is not None])


def _when(match: dict, fmt: str) -> str:
    try:
        return to_bot_tz(match["start_time"]).strftime(fmt)
    except Exception:
        return "TBD"


def _players(match: dict) -> str:
    return f"{_bold_tracked(match.get('player_a'))} v {_bold_tracked(match.get('player_b'))}"


def _result_line(match: dict) -> str:
    winner = match.get("winner")
    if not winner:
        head = f"{match.get('player_a')} v {match.get('player_b')}"
    else:
        loser = match.get("player_b") if winner == match.get("player_a") else match.get("player_a")
        head = f"🏆 {_bold_tracked(winner)} d. {_bold_tracked(loser)}"
    tail = " · ".join(part for part in (sets_inline(match, winner_first=bool(winner)), tennis_final_result_reason(match)) if part)
    return f"{head} · {tail}" if tail else head


def _entry(line: str, match: dict) -> str:
    context = _context(match)
    return f"{line}\n-# {context}" if context else line


def upcoming_embed(matches: list[dict], days: int) -> discord.Embed | None:
    """Upcoming matches grouped by day, one line each with the tournament underneath."""
    if not matches:
        return None
    blocks, current_day = [], None
    for match in matches:
        day = _when(match, "%A %d %B")
        if day != current_day:
            blocks.append(f"**{day}**")
            current_day = day
        blocks.append(_entry(f"`{_when(match, '%H:%M')}` {_players(match)}", match))
    embed = discord.Embed(title=f"Upcoming · next {days} days", description="\n".join(blocks)[:DESCRIPTION_LIMIT], color=LIST_COLOR)
    embed.set_footer(text=f"{len(matches)} match{'' if len(matches) == 1 else 'es'}")
    return embed


def finished_embed(matches: list[dict]) -> discord.Embed | None:
    if not matches:
        return None
    lines = [_entry(_result_line(m), m) for m in matches]
    return discord.Embed(title="Finished today", description="\n".join(lines)[:DESCRIPTION_LIMIT], color=FINAL_COLOR)


def schedule_embed(matches: list[dict]) -> discord.Embed | None:
    """Today's tracked tennis for the morning schedule: live, then upcoming, then finished."""
    if not matches:
        return None
    lines = []
    for match in matches:
        short = (match.get("status") or {}).get("short")
        if short == "LIVE":
            score = sets_inline(match)
            line = f"🟢 `Live` {_players(match)}" + (f" · {score}" if score else "")
        elif short == "FT":
            line = f"`FT` {_result_line(match)}"
        else:
            line = f"`{_when(match, '%H:%M')}` {_players(match)}"
        lines.append(_entry(line, match))
    embed = discord.Embed(title="🎾 Tennis", description="\n".join(lines)[:DESCRIPTION_LIMIT], color=LIST_COLOR)
    embed.set_footer(text=f"{len(matches)} match{'' if len(matches) == 1 else 'es'}")
    return embed


def tennis_command_embeds(live: list[dict], upcoming: list[dict], finished: list[dict], days: int) -> list[discord.Embed]:
    embeds = [tennis_card(m) for m in live]
    for extra in (upcoming_embed(upcoming, days), finished_embed(finished)):
        if extra:
            embeds.append(extra)
    return embeds
