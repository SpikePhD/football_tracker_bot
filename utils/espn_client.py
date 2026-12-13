# utils/espn_client.py
# ESPN public API client. No authentication required.
# Normalizes ESPN event data into the same dict shape used by api_client.py
# so the rest of the codebase can treat both sources identically.

import asyncio
import logging
import aiohttp
import re
import time
from math import ceil

logger = logging.getLogger(__name__)
_scoreboard_warning_log_keys: set[tuple[str, str | None, str]] = set()

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"
ESPN_SEARCH_BASE = "https://site.api.espn.com/apis/common/v3/search"
# Standings live under /apis/v2, not /apis/site/v2 (that path now returns 404).
ESPN_STANDINGS_BASE = "https://site.api.espn.com/apis/v2/sports/soccer"
ESPN_TIMEOUT = aiohttp.ClientTimeout(total=10)
# ESPN blocks a client that fires hundreds of requests at once (HTTP 403 on every
# endpoint for several minutes). Every ESPN request takes one of these slots.
ESPN_MAX_CONCURRENT_REQUESTS = 8
_request_slots: dict = {}


def espn_slot() -> asyncio.Semaphore:
    """The request limiter for the running event loop."""
    loop = asyncio.get_running_loop()
    slot = _request_slots.get(loop)
    if slot is None:
        _request_slots.clear()
        slot = _request_slots[loop] = asyncio.Semaphore(ESPN_MAX_CONCURRENT_REQUESTS)
    return slot


# ── Status mapping ────────────────────────────────────────────────────────────

def _map_status(state: str, period: int, description: str, status_name: str) -> str:
    """Convert ESPN status fields to an API-Football-compatible status short code."""
    desc = description.lower()
    name = status_name.upper()

    if state == "pre":
        if "POSTPONED" in name:
            return "PST"
        if "CANCELED" in name or "CANCELLED" in name:
            return "CANC"
        return "NS"

    if state == "in":
        if "halftime" in desc or "half time" in desc:
            return "HT"
        if "extra time" in desc or "EXTRA_TIME" in name:
            return "ET"
        if "penalty" in desc or "SHOOTOUT" in name:
            return "PEN"
        if period == 1:
            return "1H"
        return "2H"

    if state == "post":
        if "POSTPONED" in name:
            return "PST"
        if "CANCELED" in name or "CANCELLED" in name:
            return "CANC"
        if "ABANDONED" in name or "SUSPENDED" in name:
            return "ABD"
        return "FT"

    return "NS"


# ── Event normalization ───────────────────────────────────────────────────────

_EVENT_CLOCK_RE = re.compile(r"^\s*(\d+)\s*['’]?\s*(?:\+\s*(\d+)\s*['’]?)?")


def _normalize_event_time(detail: dict) -> dict:
    """Return the provider's displayed football minute with stoppage time."""
    clock = detail.get("clock", {}) or {}
    display_value = str(clock.get("displayValue") or "").strip()
    match = _EVENT_CLOCK_RE.match(display_value)
    if match:
        event_time = {"elapsed": int(match.group(1))}
        if match.group(2) is not None:
            event_time["extra"] = int(match.group(2))
        return event_time

    try:
        seconds = float(clock.get("value") or 0)
    except (TypeError, ValueError):
        seconds = 0
    return {"elapsed": max(0, ceil(seconds / 60))}


def _normalize_details(details: list, team_id_to_name: dict) -> list:
    """Convert ESPN competition details (goals, cards) to API-Football event format."""
    events = []
    seen: set = set()  # deduplicate ESPN duplicate entries by (minute, player, type)

    for detail in details:
        detail_type = detail.get("type", {})
        etype = detail_type.get("text", "")
        etype_id = str(detail_type.get("id", ""))
        athletes = detail.get("athletesInvolved", [])
        player_name = athletes[0].get("fullName", "N/A") if athletes else "N/A"
        event_time = _normalize_event_time(detail)
        team_id = detail.get("team", {}).get("id")
        team_name = team_id_to_name.get(team_id, "Unknown")
        is_shootout = detail.get("shootout") is True or etype_id == "104"
        is_penalty = detail.get("penaltyKick") is True or etype in ("Penalty - Scored", "Penalty")
        is_own_goal = detail.get("ownGoal") is True or etype == "Own Goal"
        is_scoring_play = (
            detail.get("scoringPlay") is True
            or detail.get("scoreValue") not in (None, 0, "0")
            or etype == "Own Goal"
            or etype.startswith("Goal")
            or etype in ("Penalty - Scored", "Penalty")
        )

        dedup_key = (
            event_time.get("elapsed"),
            event_time.get("extra"),
            player_name,
            etype,
            etype_id,
        )
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        if is_shootout and is_scoring_play:
            events.append({
                "time": event_time,
                "player": {"name": player_name},
                "team": {"id": team_id, "name": team_name},
                "type": "PenaltyShootout",
                "detail": "Scored",
                "shootout": True,
            })
        elif is_scoring_play:
            events.append({
                "time": event_time,
                "player": {"name": player_name},
                "team": {"id": team_id, "name": team_name},
                "type": "Goal",
                "detail": "Own Goal" if is_own_goal else ("Penalty" if is_penalty else "Normal Goal"),
            })
        elif etype == "Red Card":
            events.append({
                "time": event_time,
                "player": {"name": player_name},
                "team": {"id": team_id, "name": team_name},
                "type": "Card",
                "detail": "Red Card",
            })
        # Yellow cards and substitutions are intentionally ignored.
    return events


# ── Event normalization ───────────────────────────────────────────────────────

def _team_display_fields(competitor: dict) -> dict:
    """Optional presentation fields for live cards; absent values are omitted."""
    team = competitor.get("team", {}) or {}
    fields = {
        "short_name": team.get("shortDisplayName"),
        "abbreviation": team.get("abbreviation"),
        "color": team.get("color"),
        "logo": team.get("logo"),
    }
    return {key: value for key, value in fields.items() if value}


def _normalize_event(espn_event: dict, league_id: int) -> dict | None:
    """Convert a single ESPN event dict to the normalized match format."""
    try:
        competitions = espn_event.get("competitions", [])
        if not competitions:
            return None
        competition = competitions[0]

        competitors = competition.get("competitors", [])
        home = next((c for c in competitors if c.get("homeAway") == "home"), None)
        away = next((c for c in competitors if c.get("homeAway") == "away"), None)
        if not home or not away:
            return None

        # Build team ID → name lookup for detail resolution
        team_id_to_name = {
            c.get("team", {}).get("id"): (
                c.get("team", {}).get("displayName") or c.get("team", {}).get("name", "Unknown")
            )
            for c in competitors
        }

        home_team_name = (
            home.get("team", {}).get("displayName")
            or home.get("team", {}).get("name", "Home")
        )
        away_team_name = (
            away.get("team", {}).get("displayName")
            or away.get("team", {}).get("name", "Away")
        )
        home_team_id = home.get("team", {}).get("id")
        away_team_id = away.get("team", {}).get("id")

        # Status
        status_obj = espn_event.get("status", {})
        status_type = status_obj.get("type", {})
        state = status_type.get("state", "pre")
        period = status_obj.get("period", 1)
        description = status_type.get("description", "")
        status_name = status_type.get("name", "")
        status_short = _map_status(state, period, description, status_name)

        # Current match minute (live matches only)
        display_clock = status_obj.get("displayClock", "")
        try:
            elapsed_min = int(display_clock.split(":")[0]) if display_clock else int(status_obj.get("clock", 0)) // 60
        except (ValueError, IndexError):
            elapsed_min = int(status_obj.get("clock", 0)) // 60

        # Score (None before match starts)
        if state == "pre":
            home_score = None
            away_score = None
        else:
            try:
                home_score = int(home.get("score", 0) or 0)
                away_score = int(away.get("score", 0) or 0)
            except (ValueError, TypeError):
                home_score = 0
                away_score = 0

        # Events (goals and red cards)
        details = competition.get("details", [])
        events = _normalize_details(details, team_id_to_name)

        winner = None
        winner_competitor = next((c for c in competitors if c.get("winner") is True), None)
        if winner_competitor:
            winner = (
                winner_competitor.get("team", {}).get("displayName")
                or winner_competitor.get("team", {}).get("name")
            )

        return {
            "fixture": {
                "id": espn_event.get("id"),   # string, e.g. "737084"
                "date": espn_event.get("date"),  # UTC ISO, e.g. "2026-04-04T13:00Z"
                "status": {
                    "short": status_short,
                    "elapsed": elapsed_min,
                    "detail": status_type.get("detail") or "",
                    "description": description or "",
                    "name": status_name or "",
                },
            },
            "teams": {
                "home": {"id": home_team_id, "name": home_team_name, **_team_display_fields(home)},
                "away": {"id": away_team_id, "name": away_team_name, **_team_display_fields(away)},
            },
            "goals": {
                "home": home_score,
                "away": away_score,
            },
            "events": events,
            "league": {"id": league_id},
            "winner": winner,
        }

    except Exception as e:
        logger.warning(f"espn_client: Failed to normalize event {espn_event.get('id', '?')}: {e}")
        return None


# ── Team search ───────────────────────────────────────────────────────────────

_TEAM_SEARCH_TTL_SEC = 6 * 3600
_TEAM_SCHEDULE_TTL_SEC = 600
_team_search_cache: dict[str, tuple[float, tuple | None]] = {}
_team_schedule_cache: dict[tuple, tuple[float, list | None]] = {}


async def _get_json(session: aiohttp.ClientSession, url: str, params: dict | None = None) -> dict | None:
    try:
        async with espn_slot(), session.get(url, params=params, timeout=ESPN_TIMEOUT) as resp:
            if resp.status != 200:
                logger.warning("espn_client: HTTP %s for %s", resp.status, url)
                return None
            return await resp.json(content_type=None)
    except Exception as e:
        logger.warning("espn_client: request failed for %s: %s", url, e)
        return None


async def search_team_espn(
    session: aiohttp.ClientSession,
    team_name: str,
    tracked_slugs: set,
) -> tuple | None:
    """
    Search ESPN for a soccer team by name (fan nicknames included).
    Returns (espn_team_id, default_league_slug, display_name) for the best match,
    or None. Any team ESPN knows is accepted; between equally good matches a team
    from a tracked league wins. Results are cached, so repeat lookups cost nothing.
    """
    from utils.team_aliases import expand, norm

    cache_key = norm(team_name)
    cached = _team_search_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < _TEAM_SEARCH_TTL_SEC:
        return cached[1]

    def _score_item(item: dict, query: str) -> int:
        q = norm(query)
        fields = [item.get(k, "") for k in ("displayName", "name", "description", "shortName", "abbreviation")]
        names = [norm(f) for f in fields if f]
        if not names:
            return 0
        if any(n == q for n in names):
            return 100
        if any(n.startswith(q) for n in names):
            return 70
        if any(q in n for n in names):
            return 50
        return 0

    found = None
    for query in expand(team_name):
        data = await _get_json(session, ESPN_SEARCH_BASE, {"query": query, "sport": "soccer", "limit": 8})
        if data is None:
            return None  # do not cache a failed request
        best, best_rank = None, (0, 0)
        for position, item in enumerate(data.get("items", [])):
            if item.get("type") not in (None, "team") or not item.get("id"):
                continue
            score = _score_item(item, query)
            if score == 0:
                continue
            rank = (score + (5 if item.get("defaultLeagueSlug") in tracked_slugs else 0), -position)
            if best is None or rank > best_rank:
                best, best_rank = item, rank
        if best is not None:
            found = (str(best["id"]), best.get("defaultLeagueSlug", ""), best.get("displayName") or best.get("name") or query)
            break
    _team_search_cache[cache_key] = (time.monotonic(), found)
    return found


# ── Team schedule ─────────────────────────────────────────────────────────────

def _normalize_schedule_event(event: dict, slug_to_league: dict) -> dict | None:
    """Team-schedule events differ slightly from scoreboard events; adapt, then normalize."""
    competitions = event.get("competitions") or []
    if not competitions:
        return None
    competition = dict(competitions[0])
    competitors = []
    for competitor in competition.get("competitors", []):
        competitor = dict(competitor)
        team = dict(competitor.get("team") or {})
        if not team.get("logo") and team.get("logos"):
            team["logo"] = team["logos"][0].get("href")
        competitor["team"] = team
        score = competitor.get("score")
        if isinstance(score, dict):
            competitor["score"] = score.get("displayValue") or score.get("value")
        competitors.append(competitor)
    competition["competitors"] = competitors
    adapted = dict(event, competitions=[competition], status=event.get("status") or competition.get("status") or {})
    league = event.get("league") or {}
    match = _normalize_event(adapted, slug_to_league.get(league.get("slug"), 0))
    if match is None:
        return None
    match["league"].update(name=league.get("abbreviation") or league.get("name"), slug=league.get("slug"))
    match["fixture"]["status"]["state"] = (adapted["status"].get("type") or {}).get("state", "pre")
    venue = (competition.get("venue") or {}).get("fullName")
    if venue:
        match["fixture"]["venue"] = venue
    return match


async def fetch_team_schedule_espn(
    session: aiohttp.ClientSession,
    espn_team_id: int | str,
    *,
    fixtures: bool,
    slug: str = "all",
) -> list[dict] | None:
    """
    A team's matches in every competition with ONE request: upcoming fixtures
    (fixtures=True) or played matches (fixtures=False), sorted by date.
    Returns None when ESPN could not be reached. Cached for a few minutes.
    """
    key = (str(espn_team_id), fixtures, slug)
    cached = _team_schedule_cache.get(key)
    if cached and time.monotonic() - cached[0] < _TEAM_SCHEDULE_TTL_SEC:
        return cached[1]
    params = {"fixture": "true"} if fixtures else None
    data = await _get_json(session, f"{ESPN_BASE}/{slug}/teams/{espn_team_id}/schedule", params)
    if data is None:
        return None
    try:
        from config import LEAGUE_SLUG_MAP
        slug_to_league = {v: k for k, v in LEAGUE_SLUG_MAP.items()}
    except ImportError:
        slug_to_league = {}
    matches = [m for m in (_normalize_schedule_event(e, slug_to_league) for e in data.get("events", [])) if m]
    matches.sort(key=lambda m: m["fixture"].get("date") or "")
    _team_schedule_cache[key] = (time.monotonic(), matches)
    return matches


# ── Standings ─────────────────────────────────────────────────────────────────

async def fetch_standings_espn(
    session: aiohttp.ClientSession,
    slug: str,
) -> list[dict] | None:
    """
    Fetch league standings from ESPN.
    ESPN endpoint: https://site.api.espn.com/apis/v2/sports/soccer/{slug}/standings
    Returns list of team standings (normalized), an empty list for competitions
    without a table (e.g. knockout cups), or None on failure.
    """
    url = f"{ESPN_STANDINGS_BASE}/{slug}/standings"
    try:
        async with espn_slot(), session.get(url, timeout=ESPN_TIMEOUT) as resp:
            if resp.status != 200:
                logger.warning(f"ESPN standings HTTP {resp.status} for {slug}")
                return None
            data = await resp.json(content_type=None)
            return _normalize_standings(data)
    except Exception as e:
        logger.warning(f"Failed to fetch standings for {slug}: {e}")
        return None


# ESPN uses generic sport stat names; older payloads used football-specific ones.
_STANDING_STAT_NAMES = {
    "position": ("rank",),
    "points": ("points",),
    "played": ("gamesPlayed", "matchesPlayed"),
    "won": ("wins",),
    "drawn": ("ties", "draws"),
    "lost": ("losses",),
    "goals_for": ("pointsFor", "goalsFor"),
    "goals_against": ("pointsAgainst", "goalsAgainst"),
    "goal_difference": ("pointDifferential", "goalDifferential"),
}


def _standing_stat(stats: dict, field: str) -> int:
    for name in _STANDING_STAT_NAMES[field]:
        if stats.get(name) is not None:
            return int(float(stats[name]))
    return 0


def _standing_groups(data: dict) -> list[tuple[str | None, list]]:
    """Return (group name, entries) pairs from either ESPN standings layout."""
    children = data.get("children") or []
    if children:
        groups = [
            (child.get("name"), (child.get("standings") or {}).get("entries") or [])
            for child in children
        ]
        if len(groups) == 1:
            return [(None, groups[0][1])]
        return groups
    legacy = data.get("standings")
    if isinstance(legacy, list):
        return [(None, legacy)]
    if isinstance(legacy, dict):
        return [(None, legacy.get("entries") or [])]
    return []


def _normalize_standings(data: dict) -> list[dict]:
    """
    Convert ESPN standings response to our normalized format.
    ESPN response structure (one child per table; leagues have one, group
    stages have several, knockout cups have none):
    {
        "children": [
            {
                "name": "Group A",
                "standings": {"entries": [
                    {
                        "team": {"id": "359", "displayName": "Arsenal"},
                        "stats": [{"name": "rank", "value": 1.0}, {"name": "points", "value": 31.0}, ...]
                    },
                    ...
                ]}
            }
        ]
    }
    Entries from multi-table competitions carry a "group" key.
    """
    standings = []
    for group, entries in _standing_groups(data):
        table = []
        for entry in entries:
            team = entry.get("team", {})
            stats = {s.get("name"): s.get("value") for s in entry.get("stats", []) if s.get("name")}
            try:
                standing_entry = {
                    "team_id": str(team.get("id", "")),
                    "name": team.get("displayName") or team.get("name", "Unknown"),
                    **{field: _standing_stat(stats, field) for field in _STANDING_STAT_NAMES},
                }
            except (ValueError, TypeError) as e:
                logger.warning(f"Failed to parse standing entry for {team.get('displayName', '?')}: {e}")
                continue
            if group:
                standing_entry["group"] = group
            table.append(standing_entry)
        # ESPN does not always list entries in table order; unranked rows go last.
        table.sort(key=lambda row: row["position"] or float("inf"))
        standings.extend(table)

    return standings


# ── Team Roster ───────────────────────────────────────────────────────────────

async def fetch_team_roster_espn(
    session: aiohttp.ClientSession,
    team_id: str,
    slug: str | list[str] | tuple[str, ...],
) -> dict:
    """
    Fetch team roster (players + coach) from ESPN.
    ESPN endpoint: https://site.api.espn.com/apis/site/v2/sports/soccer/teams/{team_id}
    Returns a structured result classifying success, unsupported endpoints, or
    transient failure. The caller preserves previously stored roster data.
    """
    candidates = [slug] if isinstance(slug, str) else list(slug)
    candidates = [str(value) for value in dict.fromkeys(candidates) if value]
    urls = [(value, f"{ESPN_BASE}/{value}/teams/{team_id}") for value in candidates]
    urls.append(("generic", f"{ESPN_BASE}/teams/{team_id}"))
    attempts: list[dict] = []

    for scope, url in urls:
        try:
            async with espn_slot(), session.get(url, timeout=ESPN_TIMEOUT) as resp:
                attempts.append({"scope": scope, "http_status": resp.status})
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    return {
                        "status": "ok",
                        "roster": _normalize_roster(data),
                        "scope": scope,
                        "attempts": attempts,
                    }
                if resp.status in (400, 404):
                    continue
                return {
                    "status": "transient_error",
                    "roster": None,
                    "scope": scope,
                    "http_status": resp.status,
                    "attempts": attempts,
                }
        except asyncio.TimeoutError:
            attempts.append({"scope": scope, "error": "timeout"})
            return {
                "status": "transient_error",
                "roster": None,
                "scope": scope,
                "error": "timeout",
                "attempts": attempts,
            }
        except Exception as exc:
            attempts.append({"scope": scope, "error": type(exc).__name__})
            return {
                "status": "transient_error",
                "roster": None,
                "scope": scope,
                "error": type(exc).__name__,
                "attempts": attempts,
            }

    return {
        "status": "unsupported",
        "roster": None,
        "scope": "generic",
        "http_status": attempts[-1].get("http_status") if attempts else None,
        "attempts": attempts,
    }


def _normalize_roster(data: dict) -> dict:
    """
    Convert ESPN team response to our normalized format.
    ESPN response structure:
    {
        "team": {"id": "123", "displayName": "AC Milan"},
        "athletes": [
            {
                "id": "456",
                "fullName": "Olivier Giroud",
                "position": {"name": "F"},
                "jersey": "9"
            },
            ...
        ],
        "staff": [
            {
                "position": {"name": "Head Coach"},
                "fullName": "Stefano Pioli"
            },
            ...
        ]
    }
    """
    team = data.get("team", {})
    athletes = data.get("athletes", [])
    staff = data.get("staff", [])

    # Extract coach
    coach = "Unknown"
    for person in staff:
        if person.get("position", {}).get("name") == "Head Coach":
            coach = person.get("fullName", "Unknown")
            break

    # Extract players (by name, as per user preference)
    players = {}
    for athlete in athletes:
        player_name = athlete.get("fullName", "Unknown")
        if not player_name:
            continue
        players[player_name] = {
            "position": athlete.get("position", {}).get("name", "Unknown"),
            "number": athlete.get("jersey", "N/A"),
            "goals": 0,
            "assists": 0,
            "yellow_cards": 0,
            "red_cards": 0,
        }

    return {
        "name": team.get("displayName") or team.get("name", "Unknown"),
        "coach": coach,
        "players": players,
    }


# ── HTTP requests ─────────────────────────────────────────────────────────────

async def fetch_scoreboard(
    session: aiohttp.ClientSession,
    slug: str,
    date_str: str | None = None,
) -> list[dict]:
    """
    Fetch raw ESPN event dicts for a single league.
    date_str: YYYYMMDD format. Omit for today's matches.
    Returns empty list on any error.
    """
    try:
        result = await fetch_scoreboard_result(session, slug, date_str)
        return result["events"]
    except asyncio.TimeoutError:
        logger.warning(f"espn_client: Timeout fetching {slug} scoreboard.")
        return []
    except Exception as e:
        logger.warning(f"espn_client: Error fetching {slug} scoreboard: {e}")
        return []


def _log_scoreboard_warning(slug: str, date_str: str | None, reason: str, message: str) -> None:
    key = (slug, date_str, reason)
    if key in _scoreboard_warning_log_keys:
        logger.debug("%s Suppressing repeated ESPN scoreboard warning for this league/date.", message)
        return
    _scoreboard_warning_log_keys.add(key)
    logger.warning(message)


async def fetch_scoreboard_result(
    session: aiohttp.ClientSession,
    slug: str,
    date_str: str | None = None,
) -> dict:
    """
    Fetch raw ESPN events and report whether the league request succeeded.
    """
    url = f"{ESPN_BASE}/{slug}/scoreboard"
    if date_str:
        url += f"?dates={date_str}"

    try:
        async with espn_slot(), session.get(url, timeout=ESPN_TIMEOUT) as response:
            if response.status != 200:
                _log_scoreboard_warning(
                    slug,
                    date_str,
                    f"http-{response.status}",
                    f"espn_client: HTTP {response.status} for {slug} scoreboard.",
                )
                return {"ok": False, "events": []}
            data = await response.json(content_type=None)
            return {"ok": True, "events": data.get("events", [])}
    except asyncio.TimeoutError:
        _log_scoreboard_warning(
            slug,
            date_str,
            "timeout",
            f"espn_client: Timeout fetching {slug} scoreboard.",
        )
        return {"ok": False, "events": []}
    except Exception as e:
        _log_scoreboard_warning(
            slug,
            date_str,
            type(e).__name__,
            f"espn_client: Error fetching {slug} scoreboard: {e}",
        )
        return {"ok": False, "events": []}


async def fetch_all_leagues(
    session: aiohttp.ClientSession,
    slug_map: dict,  # {league_id: slug}
    date_str: str | None = None,
) -> list[dict]:
    """
    Concurrently fetch scoreboards for all leagues in slug_map.
    Returns a combined list of normalized match dicts.
    Raises no exceptions — errors per-league are logged and skipped.
    """
    summary = await fetch_all_leagues_with_summary(session, slug_map, date_str)
    return summary["matches"]


async def fetch_all_leagues_with_summary(
    session: aiohttp.ClientSession,
    slug_map: dict,  # {league_id: slug}
    date_str: str | None = None,
) -> dict:
    """
    Concurrently fetch scoreboards and return normalized matches plus request health.
    """
    tasks = [
        fetch_scoreboard_result(session, slug, date_str)
        for slug in slug_map.values()
    ]
    league_ids = list(slug_map.keys())

    results = await asyncio.gather(*tasks, return_exceptions=True)

    normalized: list[dict] = []
    success_count = 0
    failure_count = 0
    succeeded_league_ids: list[int] = []
    failed_league_ids: list[int] = []
    for league_id, result in zip(league_ids, results):
        if isinstance(result, Exception):
            failure_count += 1
            failed_league_ids.append(league_id)
            logger.warning(f"espn_client: Exception for league {league_id}: {result}")
            continue
        if result.get("ok"):
            success_count += 1
            succeeded_league_ids.append(league_id)
        else:
            failure_count += 1
            failed_league_ids.append(league_id)
        for event in result.get("events", []):
            match = _normalize_event(event, league_id)
            if match is not None:
                normalized.append(match)

    return {
        "matches": normalized,
        "success_count": success_count,
        "failure_count": failure_count,
        "succeeded_league_ids": succeeded_league_ids,
        "failed_league_ids": failed_league_ids,
    }
