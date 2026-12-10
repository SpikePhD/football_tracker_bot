# modules/live_display.py
"""
Live football display made of embed messages ("display groups").

- The spotlight group holds one match card per live spotlight-team match
  (up to MAX_EMBEDS_PER_MESSAGE in one message).
- Every other live match sits on its competition's board: one message per
  competition, drawn as a table, or as small cards while it holds at most
  BOARD_CARD_THRESHOLD matches.

The live loop calls observe() for every live match on every poll and then
flush(), which edits each group's message only when its rendering changed.
ft_handler calls finalize_fixture() when a result is confirmed. A group whose
matches have all finished gets one last edit and is then forgotten; the message
stays in the channel as the record. State persists in bot_memory/ so a restart
keeps editing the same messages.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from datetime import datetime, timedelta

import discord

from config import CHANNEL_ID, LEAGUE_NAME_MAP
from modules import api_provider, match_lifecycle, storage
from modules.discord_poster import upsert_embed_message
from utils.event_formatter import (
    format_event_minute,
    format_shootout_segments,
    is_counted_goal_event,
    normal_match_events,
)
from utils.time_utils import bot_now, utc_now

logger = logging.getLogger(__name__)

STATE_FILE = "live_display.json"
SPOTLIGHT_GROUP = "spotlight"
MAX_EMBEDS_PER_MESSAGE = 10
BOARD_CARD_THRESHOLD = 2
GOAL_FLASH = timedelta(minutes=3)
# A match not seen live for this long, without a confirmed result, is shown as ended.
STALE_FIXTURE_AFTER = timedelta(minutes=45)
# Finished groups are kept this long, so late result fixes can still edit their message
# and a late live sighting of a finished match cannot reopen it.
CLOSED_RETENTION = timedelta(hours=12)
NAME_WIDTH = 14
DEFAULT_COLOR = 0x5865F2
COMPETITION_COLORS = {
    135: 0x008FD7, 137: 0x008FD7, 547: 0x008FD7,           # Italy
    39: 0x3D195B, 45: 0x3D195B, 48: 0x3D195B, 528: 0x3D195B,  # England
    140: 0xEE8707, 143: 0xEE8707, 556: 0xEE8707,           # Spain
    2: 0x0E1E5B, 531: 0x0E1E5B,                            # Champions League, Super Cup
    3: 0xF39C12, 848: 0x2ECC71,                            # Europa League, Conference League
    15: 0xC9A227, 1: 0x8A1538, 1168: 0xC9A227,             # FIFA
    4: 0x143CDB, 5: 0x143CDB,                              # UEFA national teams
}

_ANSI_FLASH = "\u001b[1;33m"
_ANSI_DIM = "\u001b[30m"
_ANSI_RESET = "\u001b[0m"

_state: dict | None = None


# ── State ─────────────────────────────────────────────────────────────────────

def _load() -> dict:
    global _state
    if _state is None:
        loaded = storage.load(STATE_FILE, {"groups": {}})
        _state = loaded if isinstance(loaded.get("groups"), dict) else {"groups": {}}
        _state.pop("closed", None)  # replaced by closed groups kept in "groups"
    return _state


def _save() -> None:
    storage.save(STATE_FILE, _load())


def reset_state_for_tests() -> None:
    global _state
    _state = {"groups": {}}


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _group_of(fixture_id: str) -> str | None:
    """Key of the group showing this match, open or closed (the open one wins)."""
    found = None
    for key, group in _load()["groups"].items():
        if fixture_id in group["fixtures"]:
            if not group.get("closed_utc"):
                return key
            found = found or key
    return found


def _is_closed(key: str) -> bool:
    return bool(_load()["groups"][key].get("closed_utc"))


def _open_group(kind: str, league_id: int | None) -> str | None:
    for key, group in _load()["groups"].items():
        if group["kind"] == kind and group["league_id"] == league_id and not group.get("closed_utc"):
            return key
    return None


def has_fixture(fixture_id) -> bool:
    """True when this match is (or was, within CLOSED_RETENTION) on a card or board."""
    return _group_of(str(fixture_id)) is not None


# ── Views ─────────────────────────────────────────────────────────────────────

def _team_view(team: dict) -> dict:
    return {
        "name": team.get("name") or "?",
        "short": team.get("short_name") or team.get("name") or "?",
        "color": team.get("color"),
        "logo": team.get("logo"),
    }


def _event_views(match: dict, home: str, away: str) -> list[dict]:
    views = []
    for event in normal_match_events(match.get("events") or []):
        team = (event.get("team") or {}).get("name")
        side = "home" if team == home else "away" if team == away else None
        if is_counted_goal_event(event):
            detail = event.get("detail") or ""
            kind = "own_goal" if "own" in detail.lower() else "penalty" if "penalty" in detail.lower() else "goal"
        elif event.get("type") == "Card" and event.get("detail") == "Red Card":
            kind = "red"
        else:
            continue
        views.append({
            "minute": format_event_minute(event),
            "kind": kind,
            "player": (event.get("player") or {}).get("name") or "Unknown",
            "side": side,
        })
    return views


def build_view(match: dict, *, final: bool = False) -> dict:
    """JSON-safe snapshot of one match for rendering."""
    teams = match.get("teams", {})
    home, away = teams.get("home", {}), teams.get("away", {})
    score = match.get("goals") or {}
    status = match.get("fixture", {}).get("status", {}) or {}
    league_id = match.get("league", {}).get("id")
    try:
        league_id = int(league_id)
    except (TypeError, ValueError):
        league_id = None
    shootout = format_shootout_segments(match, final=final)
    return {
        "id": str(match_lifecycle.fixture_identity(match)),
        "league_id": league_id,
        "league_name": LEAGUE_NAME_MAP.get(league_id, "Football"),
        "kickoff": match.get("fixture", {}).get("date"),
        "home": _team_view(home),
        "away": _team_view(away),
        "score": [int(score.get("home") or 0), int(score.get("away") or 0)],
        "status": "FT" if final else match_lifecycle.status_short(match),
        "elapsed": status.get("elapsed"),
        "events": _event_views(match, home.get("name"), away.get("name")),
        "shootout": " | ".join(shootout) if shootout else None,
        "spotlight": api_provider.is_spotlight_fixture(match),
        # The card's logo and colour follow the spotlight team (home wins a derby).
        "focus": (api_provider.spotlight_sides(match) or ["home"])[0],
        "final": final,
    }


# ── Grouping and updates ──────────────────────────────────────────────────────

def _new_group(kind: str, league_id: int | None, now_utc: datetime) -> dict:
    return {
        "kind": kind,
        "league_id": league_id,
        "message_id": None,
        "fixtures": {},
        "goal_at": {},
        "seen_at": {},
        "opened_utc": _iso(now_utc),
        "posted_hash": None,
        "posted_utc": None,
        "closed_utc": None,
    }


def _assign_group(view: dict, now_utc: datetime) -> str:
    groups = _load()["groups"]
    existing = _group_of(view["id"])
    if existing:
        return existing
    if view["spotlight"]:
        key = _open_group("spotlight", None)
        if key is None:
            key = f"{SPOTLIGHT_GROUP}:{now_utc:%Y%m%dT%H%M%S}"
            groups[key] = _new_group("spotlight", None, now_utc)
        if len(groups[key]["fixtures"]) < MAX_EMBEDS_PER_MESSAGE:
            return key
    key = _open_group("board", view["league_id"])
    if key is None:
        key = f"board:{view['league_id']}:{now_utc:%Y%m%dT%H%M%S}"
        groups[key] = _new_group("board", view["league_id"], now_utc)
    return key


def _store_view(key: str, view: dict, now_utc: datetime) -> None:
    group = _load()["groups"][key]
    previous = group["fixtures"].get(view["id"])
    if previous is not None and sum(view["score"]) > sum(previous["score"]):
        group["goal_at"][view["id"]] = _iso(now_utc)
    group["fixtures"][view["id"]] = view
    group["seen_at"][view["id"]] = _iso(now_utc)


def observe(match: dict, now_utc: datetime | None = None) -> None:
    """Record the latest state of a live match (in memory; flush() saves and posts)."""
    now_utc = now_utc or utc_now()
    view = build_view(match)
    if view["id"] in ("None", ""):
        return
    key = _assign_group(view, now_utc)
    previous = _load()["groups"][key]["fixtures"].get(view["id"])
    if _is_closed(key) or (previous is not None and previous.get("final")):
        return
    _store_view(key, view, now_utc)


async def finalize_fixture(bot, match: dict, now_utc: datetime | None = None) -> bool:
    """
    Show a confirmed result on the match's card or board row and post the change.
    Returns False when the match was never on the display (the caller posts it
    another way). Calling it again with corrected data edits the record.
    """
    now_utc = now_utc or utc_now()
    view = build_view(match, final=True)
    key = _group_of(view["id"])
    if key is None:
        return False
    group = _load()["groups"][key]
    previous = group["fixtures"].get(view["id"], {})
    # A result is not a goal "now": keep the row from flashing and the message from moving.
    goal_at = group["goal_at"].get(view["id"])
    _store_view(key, view, now_utc)
    if previous.get("final") or _is_closed(key):
        if goal_at is None:
            group["goal_at"].pop(view["id"], None)
        else:
            group["goal_at"][view["id"]] = goal_at
    await flush(bot, now_utc, only=key)
    return True


# ── Rendering ─────────────────────────────────────────────────────────────────

def _color(view: dict | None, league_id: int | None) -> int:
    if view:
        focus = view.get("focus", "home")
        for side in (focus, "away" if focus == "home" else "home"):
            raw = (view[side].get("color") or "").lstrip("#")
            if len(raw) == 6 and raw.lower() not in ("ffffff", "000000"):
                try:
                    return int(raw, 16)
                except ValueError:
                    pass
    return COMPETITION_COLORS.get(league_id, DEFAULT_COLOR)


def _status_text(view: dict) -> str:
    status, elapsed = view["status"], view.get("elapsed")
    if view["final"] or status == "FT":
        return "Full time"
    if status == "HT":
        return "Half time"
    if status == "PEN":
        return "Penalty shoot-out"
    if status == "ET":
        return f"Extra time · {elapsed}'" if elapsed else "Extra time"
    return f"🟢 LIVE {elapsed}'" if elapsed else "🟢 LIVE"


def _minute_cell(view: dict) -> str:
    status, elapsed = view["status"], view.get("elapsed")
    if view["final"] or status == "FT":
        return "FT"
    if status in ("HT", "PEN"):
        return status
    return f"{elapsed}'" if elapsed else "LIVE"


def _event_line(event: dict, view: dict) -> str:
    team = view[event["side"]]["short"] if event["side"] else ""
    if event["kind"] == "red":
        icon, tag = "🟥", ""
    else:
        icon = "⚽"
        tag = " (pen)" if event["kind"] == "penalty" else " (og)" if event["kind"] == "own_goal" else ""
    suffix = f" · {team}" if team else ""
    return f"{icon} {event['minute']}' {event['player']}{tag}{suffix}"


def _flashing(group: dict, fixture_id: str, now_utc: datetime) -> bool:
    goal_at = _parse(group["goal_at"].get(fixture_id))
    return goal_at is not None and now_utc - goal_at < GOAL_FLASH


def render_card(view: dict, *, flash: bool, updated: str) -> discord.Embed:
    home, away = view["home"], view["away"]
    h, a = view["score"]
    lines = [f"**{_status_text(view)}**"]
    if flash:
        last_goal = next((e for e in reversed(view["events"]) if e["kind"] != "red"), None)
        lines.insert(0, f"⚽ **GOAL** · {last_goal['player']} {last_goal['minute']}'" if last_goal else "⚽ **GOAL**")
    lines += [_event_line(event, view) for event in view["events"][-12:]]
    if view.get("shootout"):
        lines.append(f"Shoot-out: {view['shootout']}")
    embed = discord.Embed(
        title=f"{home['name']} {h} – {a} {away['name']}",
        description="\n".join(lines),
        color=_color(view, view["league_id"]),
    )
    embed.set_author(name=view["league_name"])
    logo = view[view.get("focus", "home")].get("logo") if view["spotlight"] else None
    if logo:
        embed.set_thumbnail(url=logo)
    embed.set_footer(text=f"Updated {updated}")
    return embed


def _fit(name: str, width: int = NAME_WIDTH) -> str:
    return name if len(name) <= width else name[: width - 1] + "…"


def _board_row(view: dict, flash: bool) -> str:
    h, a = view["score"]
    row = f"{_minute_cell(view):>4}  {_fit(view['home']['short']):>{NAME_WIDTH}} {h}-{a} {_fit(view['away']['short']):<{NAME_WIDTH}}"
    if flash:
        return f"{_ANSI_FLASH}{row} ⚽{_ANSI_RESET}"
    if view["final"] or view["status"] == "FT":
        return f"{_ANSI_DIM}{row}{_ANSI_RESET}"
    return row


def _ordered(group: dict) -> list[dict]:
    return sorted(group["fixtures"].values(), key=lambda v: (v.get("kickoff") or "", v["home"]["short"].casefold()))


def render_board(group: dict, *, now_utc: datetime, updated: str) -> discord.Embed:
    views = _ordered(group)
    finished = sum(1 for v in views if v["final"] or v["status"] == "FT")
    live = len(views) - finished
    league_id = group["league_id"]
    name = LEAGUE_NAME_MAP.get(league_id, "Football")
    title = f"{name} · {live} live" if live else f"{name} · full time"
    if live and finished:
        title += f" · {finished} finished"
    rows = [_board_row(v, _flashing(group, v["id"], now_utc)) for v in views]
    embed = discord.Embed(title=title, description="```ansi\n" + "\n".join(rows) + "\n```", color=_color(None, league_id))
    last = max(
        ((group["goal_at"][v["id"]], v) for v in views if v["id"] in group["goal_at"]),
        key=lambda item: item[0],
        default=None,
    )
    footer = f"Updated {updated}"
    if last:
        v = last[1]
        goal = next((e for e in reversed(v["events"]) if e["kind"] != "red"), None)
        minute = f", {goal['minute']}'" if goal else ""
        footer = f"Last goal: {v['home']['short']} {v['score'][0]}-{v['score'][1]} {v['away']['short']}{minute} · {footer}"
    embed.set_footer(text=footer)
    return embed


def render_group(group: dict, *, now_utc: datetime, updated: str) -> list[discord.Embed]:
    views = _ordered(group)
    if group["kind"] == "spotlight" or len(views) <= BOARD_CARD_THRESHOLD:
        return [render_card(v, flash=_flashing(group, v["id"], now_utc), updated=updated) for v in views][:MAX_EMBEDS_PER_MESSAGE]
    return [render_board(group, now_utc=now_utc, updated=updated)]


def _embeds_hash(embeds: list[discord.Embed]) -> str:
    # to_dict() shares nested dicts with the embed, so work on a deep copy.
    payload = copy.deepcopy([embed.to_dict() for embed in embeds])
    for item in payload:
        footer = item.get("footer", {})
        if "text" in footer:  # "Updated HH:MM" alone is not a change
            footer["text"] = footer["text"].rsplit("Updated ", 1)[0]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


# ── Posting ───────────────────────────────────────────────────────────────────

def _mark_stale_fixtures(group: dict, now_utc: datetime) -> None:
    for fixture_id, view in group["fixtures"].items():
        seen = _parse(group["seen_at"].get(fixture_id))
        if not view["final"] and seen is not None and now_utc - seen > STALE_FIXTURE_AFTER:
            view["final"] = True
            view["status"] = "FT"


def _group_finished(group: dict) -> bool:
    return bool(group["fixtures"]) and all(v["final"] for v in group["fixtures"].values())


async def flush(bot, now_utc: datetime | None = None, *, only: str | None = None) -> None:
    """Post every group whose rendering changed; close groups that have finished."""
    now_utc = now_utc or utc_now()
    state = _load()
    updated = bot_now().strftime("%H:%M")
    for key in [only] if only else list(state["groups"]):
        group = state["groups"].get(key)
        if group is None or (group.get("closed_utc") and key != only):
            continue
        _mark_stale_fixtures(group, now_utc)
        embeds = render_group(group, now_utc=now_utc, updated=updated)
        if not embeds:
            state["groups"].pop(key, None)
            continue
        digest = _embeds_hash(embeds)
        if digest != group["posted_hash"]:
            posted = _parse(group.get("posted_utc"))
            bump = any(
                (goal := _parse(value)) is not None and (posted is None or goal > posted)
                for value in group["goal_at"].values()
            )
            message_id = await upsert_embed_message(bot, CHANNEL_ID, group["message_id"], embeds, bump=bump)
            if message_id is None:
                continue  # keep the change pending; the next flush retries
            group.update(message_id=message_id, posted_hash=digest, posted_utc=_iso(now_utc))
        if _group_finished(group) and not group.get("closed_utc"):
            logger.info("Live display group %s finished; message %s kept as the record.", key, group["message_id"])
            group["closed_utc"] = _iso(now_utc)
    for key, group in list(state["groups"].items()):
        closed = _parse(group.get("closed_utc"))
        if closed is not None and now_utc - closed > CLOSED_RETENTION:
            state["groups"].pop(key, None)
    _save()
