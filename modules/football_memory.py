# modules/football_memory.py
# Centralized memory management for football data (standings, teams, players, matches).
# All data is sourced from ESPN API to ensure consistency.

import json
import logging
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, List, Any

from config import (
    TRACKED_LEAGUE_IDS,
    LEAGUE_SLUG_MAP,
    LEAGUE_NAME_MAP,
    MEMORY_STALE_THRESHOLD_DAYS,
    ESPN_CACHE_TTL_SEC,
    ROSTER_UNSUPPORTED_RETRY_DAYS,
)
from modules import match_lifecycle
from modules.storage import load, save, save_json_path
from utils.event_formatter import is_counted_goal_event, is_shootout_event, prune_goal_events_to_score
from utils.time_utils import bot_now

logger = logging.getLogger(__name__)

# --- Paths and Constants ---
MEMORY_PATH = Path("bot_memory/football_memory.json")
MATCH_RETENTION_DAYS = 30  # Keep matches for last 30 days only
TEAM_STATS_KEYS = ("wins", "draws", "losses", "goals_for", "goals_against")
PLAYER_STATS_KEYS = ("goals", "assists", "yellow_cards", "red_cards")

# --- ESPN Cache (12h TTL) ---
_espn_cache: Dict[str, Any] = {}
_espn_cache_ts: Dict[str, datetime] = {}
_ROSTER_LOOKUP_STATE_FILE = "roster_lookup_state.json"
_ROSTER_LOOKUP_STATE_DEFAULT = {"version": 1, "unsupported": {}}


def _default_memory() -> Dict[str, Any]:
    """Return empty memory structure."""
    return {
        "metadata": {
            "last_full_update": None,
            "last_standings_update": None,
            "last_team_info_update": None,
        },
        "leagues": {},   # {league_id: {"name": str, "standings": list, "last_updated": str}}
        "teams": {},     # {team_id: {"name": str, "coach": str, "players": {player_name: {...}}, "stats": {...}, "last_updated": str}}
        "matches": {},   # {match_id: {"league_id": int, "home": {...}, "away": {...}, "score": {...}, "status": str, "date": str, "events": list}}
    }


def _default_team_stats() -> Dict[str, int]:
    return {key: 0 for key in TEAM_STATS_KEYS}


def _default_player_stats() -> Dict[str, int]:
    return {key: 0 for key in PLAYER_STATS_KEYS}


def _normalize_player_record(player: Dict[str, Any] | None) -> Dict[str, Any]:
    normalized = dict(player or {})
    for key, default_value in _default_player_stats().items():
        normalized[key] = int(normalized.get(key) or default_value)
    return normalized


def _normalize_players(players: Dict[str, Any] | None) -> Dict[str, Dict[str, Any]]:
    normalized: Dict[str, Dict[str, Any]] = {}
    for player_name, player_data in (players or {}).items():
        if not player_name:
            continue
        normalized[str(player_name)] = _normalize_player_record(
            player_data if isinstance(player_data, dict) else {}
        )
    return normalized


def _normalize_team_record(
    team: Dict[str, Any] | None,
    name: str = "Unknown",
) -> Dict[str, Any]:
    normalized = dict(team or {})
    normalized["name"] = normalized.get("name") or name
    normalized["coach"] = normalized.get("coach") or "Unknown"
    normalized["players"] = _normalize_players(normalized.get("players"))

    stats = dict(normalized.get("stats") or {})
    default_stats = _default_team_stats()
    for key, default_value in default_stats.items():
        stats[key] = int(stats.get(key) or default_value)
    normalized["stats"] = stats
    normalized["last_updated"] = normalized.get("last_updated") or bot_now().isoformat()
    return normalized


def _merge_team_info(
    existing_team: Dict[str, Any] | None,
    refreshed_team: Dict[str, Any],
) -> Dict[str, Any]:
    merged = _normalize_team_record(
        existing_team,
        name=refreshed_team.get("name", "Unknown"),
    )
    merged["name"] = refreshed_team.get("name") or merged["name"]
    merged["coach"] = refreshed_team.get("coach", merged.get("coach", "Unknown"))
    if refreshed_team.get("identity_provider"):
        merged["identity_provider"] = refreshed_team["identity_provider"]
    merged["last_updated"] = refreshed_team.get("last_updated") or bot_now().isoformat()

    players = merged["players"]
    for player_name, roster_player in (refreshed_team.get("players") or {}).items():
        if not player_name:
            continue
        current_player = players.get(str(player_name), {})
        refreshed_player = dict(roster_player or {})
        player_stats = {
            key: int(current_player.get(key) or 0)
            for key in PLAYER_STATS_KEYS
        }
        merged_player = _normalize_player_record({**current_player, **refreshed_player})
        for key, value in player_stats.items():
            merged_player[key] = value
        players[str(player_name)] = merged_player
    return merged


def load_memory() -> Dict[str, Any]:
    """Load memory from disk. Returns default if file doesn't exist or is corrupted."""
    if not MEMORY_PATH.exists():
        logger.info("No football memory found. Initializing empty memory.")
        return _default_memory()
    try:
        with open(MEMORY_PATH, "r", encoding="utf-8") as f:
            memory = json.load(f)
        logger.info("Football memory loaded successfully.")
        return memory
    except Exception as e:
        logger.error(f"Failed to load football memory: {e}")
        return _default_memory()


def save_memory(memory: Dict[str, Any]) -> None:
    """Atomically save memory to disk, raising when persistence fails."""
    save_json_path(MEMORY_PATH, memory, ensure_ascii=False)
    logger.info("Football memory saved successfully.")


# --- ESPN Cache Helpers ---
def _get_espn_cache(key: str) -> Optional[Any]:
    """Get cached ESPN response if still valid (TTL: ESPN_CACHE_TTL_SEC)."""
    if key not in _espn_cache or key not in _espn_cache_ts:
        return None
    if (bot_now() - _espn_cache_ts[key]).total_seconds() > ESPN_CACHE_TTL_SEC:
        del _espn_cache[key]
        del _espn_cache_ts[key]
        return None
    return _espn_cache[key]


def _set_espn_cache(key: str, data: Any) -> None:
    """Cache ESPN response with current timestamp."""
    _espn_cache[key] = data
    _espn_cache_ts[key] = bot_now()


# --- Staleness Checks ---
def check_memory_staleness(memory: Dict[str, Any]) -> Optional[str]:
    """
    Check if memory is stale (older than MEMORY_STALE_THRESHOLD_DAYS).
    Returns a warning message if stale, else None.
    """
    last_update_str = memory["metadata"].get("last_full_update")
    if not last_update_str:
        return "⚠️ Memory not initialized. Use !refresh_memory."
    try:
        last_update = datetime.fromisoformat(last_update_str.replace("Z", "+00:00"))
        if (bot_now() - last_update) > timedelta(days=MEMORY_STALE_THRESHOLD_DAYS):
            return f"⚠️ Memory outdated (last updated {last_update.strftime('%Y-%m-%d')})."
    except Exception as e:
        logger.warning(f"Failed to parse memory update timestamp: {e}")
    return None


# --- Memory Updates ---
async def update_league_standings(
    session: Any, league_id: int, slug: str
) -> Optional[Dict[str, Any]]:
    """
    Fetch standings from ESPN for a league and return normalized dict.
    Uses cache (12h TTL). On failure, returns None (caller should keep old memory).
    """
    cache_key = f"standings_{slug}"
    cached = _get_espn_cache(cache_key)
    if cached is not None:
        logger.info(f"Using cached standings for {slug}.")
        return cached

    try:
        from utils.espn_client import fetch_standings_espn
        standings = await fetch_standings_espn(session, slug)
        if standings is None:
            logger.warning(f"No standings data returned for {slug}.")
            return None
        result = {
            "name": LEAGUE_NAME_MAP.get(league_id, f"League {league_id}"),
            "standings": standings,
            "last_updated": bot_now().isoformat(),
        }
        _set_espn_cache(cache_key, result)
        return result
    except Exception as e:
        logger.error(f"Failed to update standings for league {league_id} ({slug}): {e}")
        return None


async def update_team_info(
    session: Any, team_id: str, slug: str | list[str] | tuple[str, ...]
) -> Optional[Dict[str, Any]]:
    """
    Fetch team roster (players + coach) from ESPN and return normalized dict.
    Uses cache (12h TTL). On failure, returns None.
    """
    slug_candidates = [slug] if isinstance(slug, str) else list(slug)
    slug_candidates = [str(value) for value in dict.fromkeys(slug_candidates) if value]
    cache_key = f"team_info_{team_id}_{'|'.join(slug_candidates)}"
    cached = _get_espn_cache(cache_key)
    if cached is not None:
        logger.info("Roster refresh result team=%s status=cached candidates=%s", team_id, slug_candidates)
        return cached

    lookup_state = load(_ROSTER_LOOKUP_STATE_FILE, _ROSTER_LOOKUP_STATE_DEFAULT)
    unsupported = (lookup_state.get("unsupported") or {}).get(str(team_id))
    if isinstance(unsupported, dict) and unsupported.get("slug_candidates") == slug_candidates:
        try:
            checked_at = datetime.fromisoformat(str(unsupported["checked_at"]).replace("Z", "+00:00"))
            if bot_now() - checked_at < timedelta(days=ROSTER_UNSUPPORTED_RETRY_DAYS):
                logger.info(
                    "Roster refresh result team=%s status=unsupported_cached candidates=%s retry_days=%d",
                    team_id,
                    slug_candidates,
                    ROSTER_UNSUPPORTED_RETRY_DAYS,
                )
                return None
        except (KeyError, TypeError, ValueError):
            pass

    try:
        from utils.espn_client import fetch_team_roster_espn
        fetch_result = await fetch_team_roster_espn(session, team_id, slug_candidates)
        status = fetch_result.get("status")
        if status == "unsupported":
            lookup_state.setdefault("unsupported", {})[str(team_id)] = {
                "checked_at": bot_now().isoformat(),
                "slug_candidates": slug_candidates,
                "attempts": fetch_result.get("attempts", []),
            }
            save(_ROSTER_LOOKUP_STATE_FILE, lookup_state)
            logger.info(
                "Roster refresh result team=%s status=unsupported candidates=%s attempts=%s",
                team_id,
                slug_candidates,
                fetch_result.get("attempts", []),
            )
            return None
        if status != "ok" or not isinstance(fetch_result.get("roster"), dict):
            logger.warning(
                "Roster refresh result team=%s status=transient_error candidates=%s attempts=%s",
                team_id,
                slug_candidates,
                fetch_result.get("attempts", []),
            )
            return None
        roster = fetch_result["roster"]
        if str(team_id) in (lookup_state.get("unsupported") or {}):
            lookup_state["unsupported"].pop(str(team_id), None)
            save(_ROSTER_LOOKUP_STATE_FILE, lookup_state)
        result = {
            "name": roster.get("name", f"Team {team_id}"),
            "coach": roster.get("coach", "Unknown"),
            "identity_provider": "espn",
            "players": roster.get("players", {}),
            "last_updated": bot_now().isoformat(),
        }
        _set_espn_cache(cache_key, result)
        logger.info(
            "Roster refresh result team=%s status=ok candidates=%s scope=%s players=%d",
            team_id,
            slug_candidates,
            fetch_result.get("scope"),
            len(result["players"]),
        )
        return result
    except Exception as e:
        logger.error(
            "Roster refresh result team=%s status=error candidates=%s error=%s",
            team_id,
            slug_candidates,
            type(e).__name__,
            exc_info=True,
        )
        return None


def _team_slug_candidates(memory: Dict[str, Any]) -> Dict[str, list[str]]:
    """Derive stable league-scoped roster candidates from standings and matches."""
    candidates: Dict[str, list[str]] = {}

    def add(team_id: Any, league_id: Any) -> None:
        try:
            slug_value = LEAGUE_SLUG_MAP.get(int(league_id))
        except (TypeError, ValueError):
            return
        if not slug_value or team_id in (None, ""):
            return
        values = candidates.setdefault(str(team_id), [])
        if slug_value not in values:
            values.append(slug_value)

    for league_id, league_data in memory.get("leagues", {}).items():
        for team in league_data.get("standings", []):
            add(team.get("team_id"), league_id)
    for match_data in memory.get("matches", {}).values():
        league_id = match_data.get("league_id")
        add((match_data.get("home") or {}).get("id"), league_id)
        add((match_data.get("away") or {}).get("id"), league_id)
    return candidates


async def update_match_data(
    session: Any, match: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Process a Full-Time match and return updates for memory.
    Returns: {"match": {...}, "home_team": {...}, "away_team": {...}}
    """
    match_id = match_lifecycle.fixture_identity(match)
    home_id = str(match["teams"]["home"]["id"])
    away_id = str(match["teams"]["away"]["id"])
    league_id = match["league"]["id"]

    # --- Match Data ---
    match_data = {
        "provider": match.get("provider") or "espn",
        "league_id": league_id,
        "home": {"id": home_id, "name": match["teams"]["home"]["name"]},
        "away": {"id": away_id, "name": match["teams"]["away"]["name"]},
        "score": {
            "home": match["goals"]["home"],
            "away": match["goals"]["away"],
        },
        "status": match_lifecycle.status_short(match),
        "date": match["fixture"]["date"],
        "events": match.get("events", []),
    }

    # --- Team Stats Updates ---
    home_goals = match["goals"]["home"] or 0
    away_goals = match["goals"]["away"] or 0

    home_team_update = {
        "stats": {
            "wins": 0,
            "draws": 0,
            "losses": 0,
            "goals_for": home_goals,
            "goals_against": away_goals,
        }
    }
    away_team_update = {
        "stats": {
            "wins": 0,
            "draws": 0,
            "losses": 0,
            "goals_for": away_goals,
            "goals_against": home_goals,
        }
    }

    if home_goals > away_goals:
        home_team_update["stats"]["wins"] = 1
        away_team_update["stats"]["losses"] = 1
    elif home_goals == away_goals:
        home_team_update["stats"]["draws"] = 1
        away_team_update["stats"]["draws"] = 1
    else:
        home_team_update["stats"]["losses"] = 1
        away_team_update["stats"]["wins"] = 1

    # --- Player Stats Updates (by name) ---
    player_stats_updates = {}
    for event in match.get("events", []):
        if is_shootout_event(event):
            continue
        event_type = event.get("type")
        if event_type == "Goal" and not is_counted_goal_event(event):
            continue
        player_name = event.get("player", {}).get("name")
        team_id = event.get("team", {}).get("id")

        if not player_name or not team_id:
            continue
        team_id = str(team_id)

        if team_id not in player_stats_updates:
            player_stats_updates[team_id] = {}
        if player_name not in player_stats_updates[team_id]:
            player_stats_updates[team_id][player_name] = {
                "goals": 0,
                "assists": 0,
                "yellow_cards": 0,
                "red_cards": 0,
            }

        if is_counted_goal_event(event):
            player_stats_updates[team_id][player_name]["goals"] += 1
        elif event_type == "Card":
            detail = event.get("detail", "")
            if "Yellow" in detail:
                player_stats_updates[team_id][player_name]["yellow_cards"] += 1
            elif "Red" in detail:
                player_stats_updates[team_id][player_name]["red_cards"] += 1
        # Note: Assists are not always available in ESPN events

    return {
        "match": match_data,
        "home_team": home_team_update,
        "away_team": away_team_update,
        "player_stats": player_stats_updates,
    }


# --- Public Update Functions ---
async def update_all_memory(session: Any) -> None:
    """
    Force update all memory data (standings, teams, recent matches).
    Called by !refresh_memory or at startup.
    """
    memory = load_memory()
    league_jobs: list[tuple[int, Any]] = []

    # Update standings for all tracked leagues
    for league_id in TRACKED_LEAGUE_IDS:
        slug = LEAGUE_SLUG_MAP.get(league_id)
        if slug:
            league_jobs.append((league_id, update_league_standings(session, league_id, slug)))

    # Execute standings updates
    league_ids = [league_id for league_id, _ in league_jobs]
    results = await asyncio.gather(*(job for _, job in league_jobs), return_exceptions=True)
    for league_id, result in zip(league_ids, results):
        if isinstance(result, dict):
            memory["leagues"][str(league_id)] = result

    # Update team info for all teams in tracked leagues
    # First, collect all unique team IDs from existing matches and leagues
    team_slug_candidates = _team_slug_candidates(memory)
    for league_data in memory.get("leagues", {}).values():
        for team in league_data.get("standings", []):
            team_id = team.get("team_id")
            if team_id:
                team_slug_candidates.setdefault(str(team_id), [])

    # Also include teams from existing matches
    for match_data in memory.get("matches", {}).values():
        team_slug_candidates.setdefault(str(match_data["home"]["id"]), [])
        team_slug_candidates.setdefault(str(match_data["away"]["id"]), [])

    # Update team info (roster + coach)
    team_jobs: list[tuple[str, Any]] = []
    for team_id, slug_candidates in team_slug_candidates.items():
        team_jobs.append((team_id, update_team_info(session, team_id, slug_candidates)))

    team_ids = [team_id for team_id, _ in team_jobs]
    team_results = await _run_throttled([job for _, job in team_jobs])
    for team_id, result in zip(team_ids, team_results):
        if isinstance(result, dict):
            memory["teams"][team_id] = _merge_team_info(
                memory.get("teams", {}).get(team_id),
                result,
            )

    # Prune old matches (keep last 30 days)
    now = bot_now()
    pruned_matches = {}
    for match_id, match_data in memory.get("matches", {}).items():
        match_date_str = match_data.get("date")
        if match_date_str:
            try:
                match_date = datetime.fromisoformat(match_date_str.replace("Z", "+00:00"))
                if (now - match_date) <= timedelta(days=MATCH_RETENTION_DAYS):
                    pruned_matches[match_id] = match_data
            except Exception:
                pruned_matches[match_id] = match_data
        else:
            pruned_matches[match_id] = match_data
    memory["matches"] = pruned_matches

    # Update metadata
    memory["metadata"] = {
        "last_full_update": bot_now().isoformat(),
        "last_standings_update": bot_now().isoformat(),
        "last_team_info_update": bot_now().isoformat(),
    }

    save_memory(memory)
    logger.info("All football memory updated successfully.")


async def update_standings_only(session: Any) -> None:
    """Update only league standings (called daily at midnight)."""
    memory = load_memory()
    league_jobs: list[tuple[int, Any]] = []

    for league_id in TRACKED_LEAGUE_IDS:
        slug = LEAGUE_SLUG_MAP.get(league_id)
        if slug:
            league_jobs.append((league_id, update_league_standings(session, league_id, slug)))

    league_ids = [league_id for league_id, _ in league_jobs]
    results = await asyncio.gather(*(job for _, job in league_jobs), return_exceptions=True)
    for league_id, result in zip(league_ids, results):
        if isinstance(result, dict):
            memory["leagues"][str(league_id)] = result

    memory["metadata"]["last_standings_update"] = bot_now().isoformat()
    save_memory(memory)
    logger.info("League standings updated successfully.")


# ESPN blocks a client that sends hundreds of requests at once (HTTP 403 on every
# endpoint for several minutes, live scores included), so team refreshes run a few
# at a time with a pause between them.
TEAM_REFRESH_CONCURRENCY = 2
TEAM_REFRESH_SPACING_SEC = 0.5


async def _run_throttled(jobs: list) -> list:
    """Await coroutines a few at a time; exceptions are returned, like gather(return_exceptions=True)."""
    gate = asyncio.Semaphore(TEAM_REFRESH_CONCURRENCY)

    async def run(job):
        async with gate:
            try:
                return await job
            except Exception as e:  # noqa: BLE001 - reported per team by the caller
                return e
            finally:
                await asyncio.sleep(TEAM_REFRESH_SPACING_SEC)

    return await asyncio.gather(*(run(job) for job in jobs))


def team_info_refresh_due(now_local: datetime) -> bool:
    """Weekly on Sunday, or as a catch-up after eight days; decided from the saved date, so restarts do not repeat it."""
    last_raw = load_memory()["metadata"].get("last_team_info_update")
    try:
        last = datetime.fromisoformat(last_raw) if last_raw else None
    except ValueError:
        last = None
    if last is None:
        return True
    if last.tzinfo is None and now_local.tzinfo is not None:
        last = last.replace(tzinfo=now_local.tzinfo)
    age = now_local - last
    if now_local.weekday() == 6:
        return last.date() != now_local.date() and age >= timedelta(days=1)
    return age >= timedelta(days=8)


async def update_team_info_only(session: Any) -> None:
    """Update only team info (called weekly on Sunday)."""
    memory = load_memory()
    team_slug_candidates = _team_slug_candidates(memory)

    # Collect team IDs from leagues and matches
    for league_data in memory.get("leagues", {}).values():
        for team in league_data.get("standings", []):
            team_id = team.get("team_id")
            if team_id:
                team_slug_candidates.setdefault(str(team_id), [])

    for match_data in memory.get("matches", {}).values():
        team_slug_candidates.setdefault(str(match_data["home"]["id"]), [])
        team_slug_candidates.setdefault(str(match_data["away"]["id"]), [])

    # Update team info
    team_jobs: list[tuple[str, Any]] = []
    for team_id, slug_candidates in team_slug_candidates.items():
        team_jobs.append((team_id, update_team_info(session, team_id, slug_candidates)))

    team_ids = [team_id for team_id, _ in team_jobs]
    results = await _run_throttled([job for _, job in team_jobs])
    for team_id, result in zip(team_ids, results):
        if isinstance(result, dict):
            memory["teams"][team_id] = _merge_team_info(
                memory.get("teams", {}).get(team_id),
                result,
            )

    memory["metadata"]["last_team_info_update"] = bot_now().isoformat()
    save_memory(memory)
    logger.info("Team info updated successfully.")


def _match_has_required_memory_data(match: Dict[str, Any]) -> bool:
    return (
        match.get("fixture", {}).get("id") is not None
        and match.get("league", {}).get("id") is not None
        and match.get("teams", {}).get("home", {}).get("id") is not None
        and match.get("teams", {}).get("away", {}).get("id") is not None
    )


async def update_match_in_memory(session: Any, match: Dict[str, Any]) -> dict:
    """
    Update memory with a Full-Time match.
    Called by ft_handler when a match reaches FT status.
    """
    if not match_lifecycle.is_ft(match):
        return {"updated": False, "reason": "not_ft"}

    if not _match_has_required_memory_data(match):
        return {"updated": False, "reason": "missing_required_data"}

    from modules import api_provider

    if not api_provider.is_fixture_followed(match):
        return {"updated": False, "reason": "not_followed"}

    memory = load_memory()
    match, pruned_goal_events = prune_goal_events_to_score(match)
    if pruned_goal_events:
        logger.info(
            "Pruned %d surplus goal event(s) before football memory update for fixture %s.",
            pruned_goal_events,
            match_lifecycle.fixture_identity(match),
        )

    # Process match data
    update_result = await update_match_data(session, match)
    if not update_result:
        return {"updated": False, "reason": "missing_required_data"}

    match_id = match_lifecycle.fixture_identity(match)
    home_id = str(match["teams"]["home"]["id"])
    away_id = str(match["teams"]["away"]["id"])

    if match_id in memory["matches"]:
        memory["matches"][match_id] = update_result["match"]
        save_memory(memory)
        logger.info(f"Updated stored FT match without recounting stats: {match_id}")
        return {"updated": True, "reason": "updated_existing"}

    # Store match and count its team/player stats once.
    memory["matches"][match_id] = update_result["match"]

    # Initialize or repair team records before incrementing stats.
    memory["teams"][home_id] = _normalize_team_record(
        memory["teams"].get(home_id),
        name=match["teams"]["home"]["name"],
    )
    memory["teams"][away_id] = _normalize_team_record(
        memory["teams"].get(away_id),
        name=match["teams"]["away"]["name"],
    )

    # Update team stats
    for stat in TEAM_STATS_KEYS:
        memory["teams"][home_id]["stats"][stat] += update_result["home_team"]["stats"][stat]
        memory["teams"][away_id]["stats"][stat] += update_result["away_team"]["stats"][stat]

    # Update player stats
    for team_id, players in update_result.get("player_stats", {}).items():
        if team_id not in memory["teams"]:
            continue
        for player_name, stats in players.items():
            if player_name not in memory["teams"][team_id]["players"]:
                memory["teams"][team_id]["players"][player_name] = _default_player_stats()
            else:
                memory["teams"][team_id]["players"][player_name] = _normalize_player_record(
                    memory["teams"][team_id]["players"][player_name]
                )
            for stat in PLAYER_STATS_KEYS:
                memory["teams"][team_id]["players"][player_name][stat] += stats[stat]

    save_memory(memory)
    logger.info(f"Updated memory with FT match: {match_id}")
    return {"updated": True, "reason": "updated"}


# --- Query Helpers ---
def get_league_standings(league_id: int) -> Optional[List[Dict[str, Any]]]:
    """Get standings for a league from memory."""
    memory = load_memory()
    league_data = memory.get("leagues", {}).get(str(league_id))
    if league_data:
        return league_data.get("standings")
    return None


def get_team_info(team_id: str) -> Optional[Dict[str, Any]]:
    """Get team info (roster + stats) from memory."""
    memory = load_memory()
    return memory.get("teams", {}).get(team_id)


def get_team_stats(team_id: str) -> Optional[Dict[str, Any]]:
    """Get team stats (W/D/L, goals) from memory."""
    team_info = get_team_info(team_id)
    if team_info:
        return team_info.get("stats")
    return None


def get_player_stats(team_id: str, player_name: str) -> Optional[Dict[str, Any]]:
    """Get player stats from memory."""
    team_info = get_team_info(team_id)
    if team_info and player_name in team_info.get("players", {}):
        return team_info["players"][player_name]
    return None


def get_recent_matches(team_id: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Get recent matches for a team from memory."""
    memory = load_memory()
    matches = []
    for match_id, match_data in memory.get("matches", {}).items():
        if match_data["home"]["id"] == team_id or match_data["away"]["id"] == team_id:
            matches.append(match_data)
    # Sort by date (newest first) and limit
    matches.sort(key=lambda x: x.get("date", ""), reverse=True)
    return matches[:limit]
