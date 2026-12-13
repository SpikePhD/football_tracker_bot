# modules/api_provider.py
# Unified API provider with ESPN as primary and API-Football as fallback.
# All other modules import from here instead of directly from api_client or espn_client.

import logging
import re
import unicodedata
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

import aiohttp

import asyncio

from config import (
    API_ENRICH_DAILY_CALL_BUDGET,
    API_ENRICH_MAX_CALLS_PER_TICK,
    API_ENRICH_GRACE_SEC,
    API_ENRICH_INCOMPLETE_EVENTS_COOLDOWN_SEC,
    API_ENRICH_NEGATIVE_MAPPING_TTL_SEC,
    API_ENRICH_RETRY_DELAYS_SEC as CONFIG_API_ENRICH_RETRY_DELAYS_SEC,
    API_ESPN_POLL_INTERVAL_SEC,
    API_FAILURE_THRESHOLD,
    API_FALLBACK_POLL_INTERVAL_SEC,
    API_RETRY_INTERVAL_SEC,
    API_SCOREBOARD_CACHE_TTL_SEC,
    FOOTBALL_DISPLAY_LOOKUP_WINDOW_HOURS,
    FOOTBALL_MAX_LIVE_DURATION_HOURS,
    FOLLOWED_TEAMS,
    SPOTLIGHT_TEAMS,
    LEAGUE_SLUG_MAP,
    TRACKED_LEAGUE_IDS,
    PROVIDER_TEAM_ALIASES,
    TENNIS_CACHE_TTL_SEC,
    TENNIS_FULL_DISCOVERY_INTERVAL_SEC,
    TENNIS_UPCOMING_DAYS,
    build_league_slugs,
)
from modules import match_lifecycle, match_state
from utils import espn_client
from utils import espn_tennis_client
from utils import api_client
from utils.time_utils import (
    bot_now,
    get_current_season_year,
    get_bot_local_date_string,
    parse_provider_utc,
    to_bot_tz,
    utc_now,
)
from utils.event_formatter import (
    MISSING_PLAYER_NAMES,
    is_counted_goal_event,
    normalize_api_football_events,
    prune_goal_events_to_score,
)
from utils.tennis_lifecycle import tennis_final_data_ready, tennis_record_preference

logger = logging.getLogger(__name__)

# ── Tuning constants ──────────────────────────────────────────────────────────

FAILURE_THRESHOLD = API_FAILURE_THRESHOLD
RETRY_INTERVAL_SEC = API_RETRY_INTERVAL_SEC
ESPN_POLL_INTERVAL = API_ESPN_POLL_INTERVAL_SEC
FALLBACK_POLL_INTERVAL = API_FALLBACK_POLL_INTERVAL_SEC

# ── Health state ──────────────────────────────────────────────────────────────

_espn_healthy: bool = True
_consecutive_failures: int = 0
_retry_after: datetime | None = None
_espn_request_stats_date: str | None = None
_espn_full_league_requests: int = 0
_espn_active_league_requests: int = 0

# ── Scoreboard cache ──────────────────────────────────────────────────────────

_football_scoreboard_cache: dict[str, dict] = {}
_api_football_date_cache: dict[str, dict] = {}
_espn_partial_refresh_warning_log_keys: set[tuple[str, str, tuple[int, ...]]] = set()
_cache: list[dict] = []
_cache_date: str | None = None
_cache_ts: datetime | None = None
CACHE_TTL_SEC = API_SCOREBOARD_CACHE_TTL_SEC
ESPN_FULL_DISCOVERY_INTERVAL_SEC = 30 * 60
ESPN_PAST_DATE_DISCOVERY_INTERVAL_SEC = 6 * 60 * 60

# Tennis cache
_tennis_cache: list[dict] = []
_tennis_cache_date: str | None = None
_tennis_cache_ts: datetime | None = None
_tennis_source_cache: dict[tuple[str, str | None], dict] = {}
_tennis_last_discovery_ts: datetime | None = None
_tennis_stats_date: str | None = None
_tennis_stats = {
    "discovery": 0,
    "targeted": 0,
    "successful": 0,
    "timeout": 0,
    "http_error": 0,
    "other_error": 0,
    "total": 0,
}
_tennis_last_success_ts: datetime | None = None
_TRACKED_SLUGS: set[str] = set(LEAGUE_SLUG_MAP.values())
_enrich_attempted_date: str | None = None
_enrich_tick_key: str | None = None
_enrich_tick_count: int = 0
_enrich_retry_states: dict[str, dict] = {}
_api_fixture_id_cache: dict[str, int] = {}
_api_fixture_id_cache_date: str | None = None
_api_live_fixtures_cache: dict | None = None
_api_live_fixtures_cache_ts: datetime | None = None
_api_fixture_events_cache: dict[int, dict] = {}
_api_fixture_id_negative_cache: dict[str, dict] = {}
_api_fixture_id_prelink_negative_cache: dict[str, dict] = {}
_best_known_events_by_espn_fixture: dict[str, dict] = {}
_best_known_reuse_log_keys: set[str] = set()
_enrich_api_call_count_date: str | None = None
_enrich_api_call_count: int = 0
_enrich_budget_exhausted_logged_date: str | None = None
API_ENRICH_RETRY_DELAYS_SEC = CONFIG_API_ENRICH_RETRY_DELAYS_SEC
API_LIVE_FIXTURES_CACHE_TTL_SEC = 60
API_FIXTURE_EVENTS_CACHE_TTL_SEC = 90

EVENTS_COMPLETE = "complete"
EVENTS_PENDING_ENRICHMENT = "pending_enrichment"
EVENTS_EXHAUSTED_MISSING = "exhausted_missing"
_EVENT_COMPLETENESS_STATUSES = {
    EVENTS_COMPLETE,
    EVENTS_PENDING_ENRICHMENT,
    EVENTS_EXHAUSTED_MISSING,
}


# ── Health management ─────────────────────────────────────────────────────────

def is_espn_healthy() -> bool:
    """
    Returns whether ESPN is currently the active provider.
    """
    return _espn_healthy


def _retry_window_elapsed() -> bool:
    return (not _espn_healthy) and (_retry_after is not None) and (bot_now() >= _retry_after)


def _should_try_espn_now() -> bool:
    """Returns True when ESPN should be queried (primary mode or retry probe window)."""
    if _espn_healthy:
        return True
    if _retry_window_elapsed():
        retry_str = _retry_after.strftime("%H:%M") if _retry_after else "N/A"
        logger.info(f"🟢 [APIProvider] ESPN retry window elapsed ({retry_str}) — probing ESPN now.")
        return True
    return False


def get_poll_interval() -> int:
    """Returns the current polling interval in seconds."""
    return ESPN_POLL_INTERVAL if _espn_healthy else FALLBACK_POLL_INTERVAL


def get_status() -> dict:
    """Return a snapshot of the current provider state for !api command."""
    _record_espn_league_requests("status", 0)
    healthy = is_espn_healthy()
    retry_local = _retry_after.astimezone(bot_now().tzinfo) if _retry_after else None
    return {
        "active_provider": "ESPN" if healthy else "API-Football",
        "espn_healthy": healthy,
        "consecutive_failures": _consecutive_failures,
        "retry_after": retry_local,
        "poll_interval": get_poll_interval(),
        "espn_league_requests_today": {
            "full_discovery": _espn_full_league_requests,
            "active_refresh": _espn_active_league_requests,
            "total": _espn_full_league_requests + _espn_active_league_requests,
        },
    }


def _record_espn_league_requests(refresh_type: str, count: int) -> None:
    global _espn_request_stats_date, _espn_full_league_requests, _espn_active_league_requests
    today = get_bot_local_date_string()
    if _espn_request_stats_date != today:
        _espn_request_stats_date = today
        _espn_full_league_requests = 0
        _espn_active_league_requests = 0
    if refresh_type == "active":
        _espn_active_league_requests += int(count)
    else:
        _espn_full_league_requests += int(count)


def _log_espn_partial_refresh_warning(
    provider_date: str,
    refresh_type: str,
    failed_league_ids: set[int],
    message: str,
) -> None:
    key = (provider_date, refresh_type, tuple(sorted(failed_league_ids)))
    if key in _espn_partial_refresh_warning_log_keys:
        logger.debug("%s Suppressing repeated ESPN partial-refresh warning for this date/league set.", message)
        return
    _espn_partial_refresh_warning_log_keys.add(key)
    logger.warning(message)


def _mark_espn_success() -> None:
    global _espn_healthy, _consecutive_failures, _retry_after
    was_fallback = not _espn_healthy
    _espn_healthy = True
    _consecutive_failures = 0
    _retry_after = None
    if was_fallback:
        logger.info(
            f"🟢 [APIProvider] ESPN probe succeeded. "
            f"SWITCHING BACK TO ESPN PRIMARY. Poll interval: {ESPN_POLL_INTERVAL}s."
        )


def _mark_espn_failure() -> None:
    global _espn_healthy, _consecutive_failures, _retry_after
    if not _espn_healthy:
        _retry_after = bot_now() + timedelta(seconds=RETRY_INTERVAL_SEC)
        retry_str = _retry_after.strftime("%H:%M")
        logger.warning(
            f"🟡 [APIProvider] ESPN retry probe failed while on fallback. "
            f"Next retry at {retry_str}."
        )
        return

    _consecutive_failures += 1

    if _espn_healthy:
        if _consecutive_failures < FAILURE_THRESHOLD:
            logger.warning(
                f"⚠️ [APIProvider] ESPN request failed "
                f"({_consecutive_failures}/{FAILURE_THRESHOLD} failures). Still using ESPN."
            )
        else:
            _espn_healthy = False
            _retry_after = bot_now() + timedelta(seconds=RETRY_INTERVAL_SEC)
            retry_str = _retry_after.strftime("%H:%M")
            logger.error(
                f"🔴 [APIProvider] ESPN unreachable after {FAILURE_THRESHOLD} consecutive failures. "
                f"SWITCHING TO API-FOOTBALL FALLBACK."
            )
            logger.error(
                f"🔴 [APIProvider] Poll interval changed: "
                f"{ESPN_POLL_INTERVAL}s → {FALLBACK_POLL_INTERVAL}s. "
                f"Will retry ESPN at {retry_str}."
            )


# ── Scoreboard cache ──────────────────────────────────────────────────────────

def _match_league_id(match: dict) -> int | None:
    """Return a normalized league ID from provider or persisted match data."""
    try:
        return int(match.get("league", {}).get("id"))
    except (TypeError, ValueError):
        return None


def is_fixture_followed(match: dict) -> bool:
    """Select catalog fixtures by full coverage or an exact provider team ID.

    A canonical ESPN fixture ID does not turn API-Football team IDs into ESPN
    team IDs. Historical ESPN scoreboard records omit a provider annotation.
    """
    league_id = _match_league_id(match)
    if league_id not in LEAGUE_SLUG_MAP:
        return False
    if league_id in TRACKED_LEAGUE_IDS:
        return True
    provider = match.get("provider") or match.get("source") or match.get("fixture", {}).get("provider") or "espn"
    field = {"espn": "espn_id", "api_football": "api_football_id"}.get(provider)
    if field is None:
        return False
    followed_ids = {str(team[field]) for team in FOLLOWED_TEAMS if team.get(field)}
    return any(
        str((match.get("teams", {}).get(side) or {}).get("id")) in followed_ids
        for side in ("home", "away")
    )


def spotlight_sides(match: dict) -> list[str]:
    """Sides ("home"/"away") played by spotlight teams, by exact provider-specific team ID."""
    provider = match.get("provider") or match.get("source") or match.get("fixture", {}).get("provider") or "espn"
    field = {"espn": "espn_id", "api_football": "api_football_id"}.get(provider)
    if field is None:
        return []
    spotlight_ids = {str(team[field]) for team in SPOTLIGHT_TEAMS if team.get(field)}
    return [
        side for side in ("home", "away")
        if str((match.get("teams", {}).get(side) or {}).get("id")) in spotlight_ids
    ]


def is_spotlight_fixture(match: dict) -> bool:
    """True when either team is a spotlight team."""
    return bool(spotlight_sides(match))


def is_persisted_fixture_followed(state: dict) -> bool:
    """Re-evaluate saved FT work after configuration changes without deleting it."""
    selection_fixture = state.get("selection_fixture")
    if selection_fixture is not None:
        return is_fixture_followed(selection_fixture)
    # Older state has no league/team identity. Preserve default full coverage;
    # selective configurations wait for discovery to identify that fixture.
    return set(LEAGUE_SLUG_MAP).issubset(TRACKED_LEAGUE_IDS)


async def _get_cached_scoreboard_for_date(
    session: aiohttp.ClientSession,
    provider_date: str,
    *,
    force_refresh: bool = False,
) -> list[dict]:
    """Return one ESPN provider-date scoreboard with TTL caching."""
    global _cache, _cache_date, _cache_ts

    now = bot_now()
    cached = _football_scoreboard_cache.get(provider_date)
    if cached is None and _cache_date == provider_date and _cache_ts is not None:
        cached = {"matches": _cache, "fetched_at": _cache_ts}
    if (
        not force_refresh
        and cached
        and (now - cached["fetched_at"]).total_seconds() < CACHE_TTL_SEC
    ):
        return cached["matches"]

    logger.info(
        f"[APIProvider] Fetching ESPN scoreboard for {provider_date} "
        f"({len(LEAGUE_SLUG_MAP)} leagues concurrently)..."
    )
    date_str = provider_date.replace("-", "")

    try:
        _record_espn_league_requests("full", len(LEAGUE_SLUG_MAP))
        summary = await espn_client.fetch_all_leagues_with_summary(session, LEAGUE_SLUG_MAP, date_str)
        results = summary["matches"]
        success_count = summary["success_count"]
        failure_count = summary["failure_count"]
        succeeded_league_ids = set(summary.get("succeeded_league_ids", []))
        failed_league_ids = set(summary.get("failed_league_ids", []))
    except Exception as e:
        logger.error(f"[APIProvider] Unexpected error from espn_client: {e}", exc_info=True)
        results = []
        success_count = 0
        failure_count = len(LEAGUE_SLUG_MAP)
        succeeded_league_ids = set()
        failed_league_ids = set(LEAGUE_SLUG_MAP)

    if success_count == 0:
        logger.warning(
            f"[APIProvider] ESPN scoreboard fetch had no successful league responses "
            f"({failure_count} failed); treating as provider failure."
        )
        _mark_espn_failure()
        if not cached:
            return []
        return cached["matches"]

    _mark_espn_success()
    if results:
        if failure_count > 0 and cached:
            stale_matches = [
                m for m in cached["matches"]
                if _match_league_id(m) in failed_league_ids
            ]
            matches = [*results, *stale_matches]
            _log_espn_partial_refresh_warning(
                provider_date,
                "merged-stale-cache",
                failed_league_ids,
                f"[APIProvider] ESPN partial refresh merged with stale cache for {provider_date}: "
                f"{len(succeeded_league_ids)} league(s) fresh, "
                f"{len(failed_league_ids)} league(s) preserved.",
            )
        else:
            matches = results
    elif failure_count > 0 and cached:
        matches = [
            m for m in cached["matches"]
            if _match_league_id(m) in failed_league_ids
        ]
        _log_espn_partial_refresh_warning(
            provider_date,
            "stale-only",
            failed_league_ids,
            f"[APIProvider] ESPN partial refresh returned no fresh matches; "
            f"preserved {len(matches)} stale match(es) from failed league(s).",
        )
    else:
        matches = []

    league_fetched_at = dict(cached.get("league_fetched_at", {})) if cached else {}
    for league_id in succeeded_league_ids:
        league_fetched_at[str(league_id)] = now
    _football_scoreboard_cache[provider_date] = {
        "matches": matches,
        "fetched_at": now,
        "full_fetched_at": now,
        "league_fetched_at": league_fetched_at,
    }
    _cache = matches
    _cache_date = provider_date
    _cache_ts = now
    logger.info(
        f"[APIProvider] ESPN scoreboard for {provider_date}: {len(matches)} matches "
        f"({success_count} league responses ok, {failure_count} failed)."
    )
    return matches


def _espn_discovery_interval_sec(provider_date: str, now_utc: datetime) -> int:
    try:
        provider_day = datetime.strptime(provider_date, "%Y-%m-%d").date()
    except ValueError:
        return ESPN_FULL_DISCOVERY_INTERVAL_SEC
    local_today = to_bot_tz(now_utc).date()
    if provider_day < local_today:
        return ESPN_PAST_DATE_DISCOVERY_INTERVAL_SEC
    return ESPN_FULL_DISCOVERY_INTERVAL_SEC


def _fixture_needs_active_espn_refresh(match: dict, now_utc: datetime) -> bool:
    if match_lifecycle.is_live(match):
        return True

    if match_lifecycle.is_terminal(match):
        if not match_lifecycle.is_ft(match):
            return False
        fixture_id = match_lifecycle.fixture_identity(match)
        state = match_state.get_fixture_state(fixture_id) if fixture_id else None
        if not state:
            return True
        if not (state.get("ft_announced") and state.get("memory_updated")):
            return True
        return (
            state.get("event_completeness_status") == EVENTS_EXHAUSTED_MISSING
            and state.get("ft_message_id") is not None
        )

    return match_lifecycle.should_track_fixture(match, now_utc)


def _active_espn_league_ids(cached: dict, now_utc: datetime) -> set[int]:
    league_ids: set[int] = set()
    for match in cached.get("matches", []):
        if not is_fixture_followed(match):
            continue
        if not _fixture_needs_active_espn_refresh(match, now_utc):
            continue
        league_id = _match_league_id(match)
        if league_id in LEAGUE_SLUG_MAP:
            league_ids.add(league_id)
    return league_ids


async def _refresh_active_espn_leagues(
    session: aiohttp.ClientSession,
    provider_date: str,
    cached: dict,
    league_ids: set[int],
    *,
    force_refresh: bool = False,
) -> list[dict]:
    global _cache, _cache_date, _cache_ts

    now = bot_now()
    league_fetched_at = dict(cached.get("league_fetched_at", {}))
    due_league_ids = set()
    for league_id in league_ids:
        last_refresh = league_fetched_at.get(str(league_id)) or cached.get("fetched_at")
        if (
            force_refresh
            or last_refresh is None
            or (now - last_refresh).total_seconds() >= CACHE_TTL_SEC
        ):
            due_league_ids.add(league_id)
    if not due_league_ids:
        return cached.get("matches", [])

    slug_map = {
        league_id: LEAGUE_SLUG_MAP[league_id]
        for league_id in LEAGUE_SLUG_MAP
        if league_id in due_league_ids
    }
    logger.debug(
        "[APIProvider] Refreshing ESPN active scoreboards for %s (%d/%d tracked leagues).",
        provider_date,
        len(slug_map),
        len(LEAGUE_SLUG_MAP),
    )
    date_str = provider_date.replace("-", "")
    try:
        _record_espn_league_requests("active", len(slug_map))
        summary = await espn_client.fetch_all_leagues_with_summary(session, slug_map, date_str)
    except Exception as exc:
        logger.error("[APIProvider] Unexpected active ESPN refresh error: %s", exc, exc_info=True)
        summary = {
            "matches": [],
            "success_count": 0,
            "failure_count": len(slug_map),
            "succeeded_league_ids": [],
            "failed_league_ids": list(slug_map),
        }

    success_count = int(summary.get("success_count", 0))
    failure_count = int(summary.get("failure_count", 0))
    succeeded_league_ids = {int(value) for value in summary.get("succeeded_league_ids", [])}
    failed_league_ids = {int(value) for value in summary.get("failed_league_ids", [])}
    if success_count == 0:
        logger.warning(
            "[APIProvider] Active ESPN refresh had no successful league responses (%d failed).",
            failure_count,
        )
        _mark_espn_failure()
        return cached.get("matches", [])

    _mark_espn_success()
    fresh_matches = list(summary.get("matches", []))
    preserved_matches = [
        match
        for match in cached.get("matches", [])
        if _match_league_id(match) not in succeeded_league_ids
    ]
    # Put fresh matches last so they win if legacy cache data contains a duplicate.
    matches = _dedupe_by_fixture_id([*preserved_matches, *fresh_matches])
    for league_id in succeeded_league_ids:
        league_fetched_at[str(league_id)] = now
    full_fetched_at = cached.get("full_fetched_at") or cached.get("fetched_at")
    _football_scoreboard_cache[provider_date] = {
        **cached,
        "matches": matches,
        "fetched_at": now,
        "full_fetched_at": full_fetched_at,
        "league_fetched_at": league_fetched_at,
    }
    _cache = matches
    _cache_date = provider_date
    _cache_ts = now
    if failed_league_ids:
        _log_espn_partial_refresh_warning(
            provider_date,
            "active-targeted",
            failed_league_ids,
            f"[APIProvider] ESPN active refresh preserved stale data for "
            f"{len(failed_league_ids)} failed league(s) on {provider_date}.",
        )
    logger.debug(
        "[APIProvider] ESPN active refresh for %s: %d match(es), %d league response(s) ok, %d failed.",
        provider_date,
        len(matches),
        success_count,
        failure_count,
    )
    return matches


async def _probe_espn_recovery(
    session: aiohttp.ClientSession,
    provider_dates: list[str],
    now_utc: datetime,
) -> bool:
    if not provider_dates:
        return False
    local_today = to_bot_tz(now_utc).date().isoformat()
    provider_date = local_today if local_today in provider_dates else provider_dates[0]
    cached = _football_scoreboard_cache.get(provider_date)
    if cached is None:
        stale = bot_now() - timedelta(seconds=ESPN_FULL_DISCOVERY_INTERVAL_SEC + 1)
        cached = {
            "matches": [],
            "fetched_at": stale,
            "full_fetched_at": stale,
            "league_fetched_at": {},
        }
    active_ids = _active_espn_league_ids(cached, now_utc)
    probe_id = next(iter(active_ids), next(iter(LEAGUE_SLUG_MAP)))
    logger.info(
        "[APIProvider] Probing ESPN recovery with league %s on %s.",
        probe_id,
        provider_date,
    )
    await _refresh_active_espn_leagues(
        session,
        provider_date,
        cached,
        {probe_id},
        force_refresh=True,
    )
    return _espn_healthy


async def _get_discovery_scoreboard_for_date(
    session: aiohttp.ClientSession,
    provider_date: str,
    now_utc: datetime,
) -> list[dict]:
    cached = _football_scoreboard_cache.get(provider_date)
    if cached is None:
        return await _get_cached_scoreboard_for_date(session, provider_date)
    full_fetched_at = cached.get("full_fetched_at") or cached.get("fetched_at")
    interval = _espn_discovery_interval_sec(provider_date, now_utc)
    if full_fetched_at and (bot_now() - full_fetched_at).total_seconds() < interval:
        return cached.get("matches", [])
    return await _get_cached_scoreboard_for_date(session, provider_date, force_refresh=True)


async def _get_active_scoreboard_for_date(
    session: aiohttp.ClientSession,
    provider_date: str,
    now_utc: datetime,
) -> list[dict]:
    cached = _football_scoreboard_cache.get(provider_date)
    if cached is None:
        return await _get_cached_scoreboard_for_date(session, provider_date)

    full_fetched_at = cached.get("full_fetched_at") or cached.get("fetched_at")
    interval = _espn_discovery_interval_sec(provider_date, now_utc)
    if full_fetched_at is None or (bot_now() - full_fetched_at).total_seconds() >= interval:
        return await _get_cached_scoreboard_for_date(session, provider_date, force_refresh=True)

    active_league_ids = _active_espn_league_ids(cached, now_utc)
    if not active_league_ids:
        return cached.get("matches", [])
    return await _refresh_active_espn_leagues(
        session,
        provider_date,
        cached,
        active_league_ids,
    )


async def _get_cached_scoreboard(session: aiohttp.ClientSession) -> list[dict]:
    """Compatibility wrapper for the configured display date."""
    return await _get_cached_scoreboard_for_date(session, get_bot_local_date_string())


def _provider_dates_for_window(start_utc: datetime, end_utc: datetime) -> list[str]:
    start_day = to_bot_tz(start_utc).date()
    end_day = to_bot_tz(end_utc).date()
    dates = []
    day = start_day
    while day <= end_day:
        dates.append(day.isoformat())
        day += timedelta(days=1)
    return list(dict.fromkeys(dates))


def _dedupe_by_fixture_id(matches: list[dict]) -> list[dict]:
    deduped: dict[str, dict] = {}
    for match in matches:
        fixture_id = match_lifecycle.fixture_identity(match)
        if fixture_id is not None:
            deduped[str(fixture_id)] = match
    return list(deduped.values())


def _cached_espn_matches() -> list[dict]:
    candidates: dict[str, dict] = {}
    for cached in _football_scoreboard_cache.values():
        for match in cached.get("matches", []):
            if match.get("provider") == "api_football":
                continue
            raw_id = match.get("fixture", {}).get("id")
            if raw_id is not None:
                candidates[str(raw_id)] = match
    for match in _cache:
        if match.get("provider") == "api_football":
            continue
        raw_id = match.get("fixture", {}).get("id")
        if raw_id is not None:
            candidates[str(raw_id)] = match
    return list(candidates.values())


def _map_api_football_to_cached_espn(api_match: dict) -> str | None:
    api_fixture_id = api_match.get("fixture", {}).get("id")
    if api_fixture_id is None:
        return None

    best: tuple[float, str] | None = None
    for espn_match in _cached_espn_matches():
        try:
            league_id = int(espn_match.get("league", {}).get("id"))
        except (TypeError, ValueError):
            continue
        matched_api_id, confidence = _match_api_fixture_candidate(
            espn_match,
            [api_match],
            league_id,
        )
        if matched_api_id is None or str(matched_api_id) != str(api_fixture_id):
            continue
        espn_fixture_id = espn_match.get("fixture", {}).get("id")
        if espn_fixture_id is None:
            continue
        if best is None or confidence > best[0]:
            best = (confidence, str(espn_fixture_id))
    return best[1] if best else None


def _annotate_api_football_fixture(match: dict) -> dict:
    raw_fixture_id = match.get("fixture", {}).get("id")
    if raw_fixture_id is None:
        return {**match, "provider": "api_football"}

    api_fixture_id = str(raw_fixture_id)
    annotated = {
        **match,
        "provider": "api_football",
        "provider_fixture_id": api_fixture_id,
        "provider_ids": {
            **(match.get("provider_ids") if isinstance(match.get("provider_ids"), dict) else {}),
            "api_football": api_fixture_id,
        },
    }

    canonical_id = match.get("canonical_fixture_id")
    if canonical_id is None:
        canonical_id = match_state.find_canonical_fixture_id("api_football", api_fixture_id)
    if canonical_id is None:
        canonical_id = _map_api_football_to_cached_espn(annotated)

    if canonical_id is not None and str(canonical_id) != api_fixture_id:
        canonical_id = str(canonical_id)
        annotated["canonical_fixture_id"] = canonical_id
        annotated["provider_ids"] = {
            **annotated["provider_ids"],
            "espn": canonical_id,
            "api_football": api_fixture_id,
        }
        match_state.link_provider_fixture_id(canonical_id, "espn", canonical_id)
        match_state.link_provider_fixture_id(canonical_id, "api_football", api_fixture_id)

    return annotated


def _annotate_api_football_fixtures(matches: list[dict]) -> list[dict]:
    return [_annotate_api_football_fixture(match) for match in matches]


def _remember_api_fixture_mapping(espn_fixture_id: str, api_fixture_id) -> None:
    _api_fixture_id_cache[str(espn_fixture_id)] = api_fixture_id
    try:
        match_state.link_provider_fixture_id(str(espn_fixture_id), "espn", str(espn_fixture_id))
        match_state.link_provider_fixture_id(str(espn_fixture_id), "api_football", str(api_fixture_id))
    except Exception as exc:
        logger.warning(
            "[Enrich] Could not persist ESPN/API-Football fixture mapping %s -> %s: %s",
            espn_fixture_id,
            api_fixture_id,
            exc,
        )


async def _fetch_api_football_date(session: aiohttp.ClientSession, provider_date: str) -> list[dict]:
    now = bot_now()
    cached = _api_football_date_cache.get(provider_date)
    if cached and (now - cached["fetched_at"]).total_seconds() < CACHE_TTL_SEC:
        return cached["matches"]

    raw_matches = await api_client.fetch_fixtures_by_date(session, provider_date)
    matches = _annotate_api_football_fixtures([
        match for match in raw_matches
        if is_fixture_followed({**match, "provider": "api_football"})
    ])
    _api_football_date_cache[provider_date] = {"matches": matches, "fetched_at": now}
    return matches


async def _fetch_api_football_live_matches(session: aiohttp.ClientSession) -> list[dict]:
    global _api_live_fixtures_cache, _api_live_fixtures_cache_ts

    now = bot_now()
    if (
        _api_live_fixtures_cache is not None
        and _api_live_fixtures_cache_ts is not None
        and (now - _api_live_fixtures_cache_ts).total_seconds() < API_LIVE_FIXTURES_CACHE_TTL_SEC
    ):
        response = _api_live_fixtures_cache.get("response")
        return response if isinstance(response, list) else []

    raw_matches = await api_client.fetch_live_fixtures(session)
    matches = _annotate_api_football_fixtures([
        match for match in raw_matches
        if is_fixture_followed({**match, "provider": "api_football"})
    ])
    _api_live_fixtures_cache = {"response": matches}
    _api_live_fixtures_cache_ts = now
    return matches


async def fetch_football_window(
    session: aiohttp.ClientSession,
    start_utc: datetime,
    end_utc: datetime,
    now_utc: datetime | None = None,
    *,
    refresh_mode: str = "discovery",
) -> list[dict]:
    now_utc = now_utc or utc_now()
    provider_dates = _provider_dates_for_window(start_utc, end_utc)
    if _should_try_espn_now():
        if not _espn_healthy and not await _probe_espn_recovery(session, provider_dates, now_utc):
            return []
        if refresh_mode not in {"active", "discovery"}:
            raise ValueError(f"Unsupported ESPN refresh mode: {refresh_mode}")
        scoreboard_getter = (
            _get_active_scoreboard_for_date
            if refresh_mode == "active"
            else _get_discovery_scoreboard_for_date
        )
        date_results = await asyncio.gather(
            *(scoreboard_getter(session, provider_date, now_utc) for provider_date in provider_dates)
        )
        matches = _dedupe_by_fixture_id([m for result in date_results for m in result])
        if not _espn_healthy:
            logger.warning("[APIProvider] ESPN became unhealthy during window fetch.")
            return []
    else:
        if api_client.is_quota_exceeded_today():
            logger.warning("[APIProvider] API-Football quota exhausted. Skipping fallback window fetch.")
            return []
        date_results = await asyncio.gather(
            *(_fetch_api_football_date(session, provider_date) for provider_date in provider_dates)
        )
        matches = _dedupe_by_fixture_id(_annotate_api_football_fixtures([m for result in date_results for m in result]))

    start_utc = start_utc.astimezone(timezone.utc)
    end_utc = end_utc.astimezone(timezone.utc)
    filtered = []
    for match in matches:
        if not is_fixture_followed(match):
            continue
        kickoff = match_lifecycle.fixture_kickoff_utc(match)
        if match_lifecycle.is_live(match):
            filtered.append(match)
        elif kickoff and start_utc <= kickoff <= end_utc:
            filtered.append(match)
        elif match_lifecycle.is_recently_finished(match, now_utc):
            filtered.append(match)
    return _dedupe_by_fixture_id(filtered)


async def fetch_relevant_football(session: aiohttp.ClientSession, now_utc: datetime | None = None) -> list[dict]:
    now_utc = now_utc or utc_now()
    start_utc, end_utc = match_lifecycle.provider_window(now_utc)
    return await fetch_football_window(
        session,
        start_utc,
        end_utc,
        now_utc=now_utc,
        refresh_mode="active",
    )


async def fetch_display_football(session: aiohttp.ClientSession, now_utc: datetime | None = None) -> list[dict]:
    now_utc = now_utc or utc_now()
    start_utc = now_utc - timedelta(hours=FOOTBALL_DISPLAY_LOOKUP_WINDOW_HOURS)
    end_utc = now_utc + timedelta(hours=FOOTBALL_DISPLAY_LOOKUP_WINDOW_HOURS)
    return await fetch_football_window(session, start_utc, end_utc, now_utc=now_utc)


async def fetch_upcoming_football_schedule(
    session: aiohttp.ClientSession,
    now_utc: datetime,
    horizon_hours: int,
) -> list[dict]:
    """Future and recently-started fixtures used to plan scheduler wake-up times."""
    now_utc = now_utc.astimezone(timezone.utc)
    start_utc = now_utc - timedelta(hours=FOOTBALL_MAX_LIVE_DURATION_HOURS)
    matches = await fetch_football_window(
        session,
        start_utc,
        now_utc + timedelta(hours=horizon_hours),
        now_utc=now_utc,
    )
    upcoming = []
    for match in matches:
        kickoff = match_lifecycle.fixture_kickoff_utc(match)
        if not kickoff or match_lifecycle.is_terminal(match):
            continue
        kickoff = kickoff.astimezone(timezone.utc)
        if kickoff >= now_utc or now_utc - kickoff <= timedelta(hours=FOOTBALL_MAX_LIVE_DURATION_HOURS):
            upcoming.append(match)
    return _dedupe_by_fixture_id(upcoming)


async def fetch_day(session: aiohttp.ClientSession) -> list[dict]:
    """Display snapshot wrapper over the wider configured football lookup."""
    return await fetch_display_football(session, utc_now())


async def fetch_live(
    session: aiohttp.ClientSession,
    now_utc: datetime | None = None,
    relevant_matches: list[dict] | None = None,
) -> list[dict]:
    """Currently in-progress matches from the rolling football lookup."""
    now_utc = now_utc or utc_now()
    matches = list(relevant_matches) if relevant_matches is not None else await fetch_relevant_football(session, now_utc)
    if not _espn_healthy:
        if api_client.is_quota_exceeded_today():
            logger.warning("[APIProvider] API-Football quota exhausted. Skipping fallback live endpoint fetch.")
        else:
            matches = _dedupe_by_fixture_id([*matches, *await _fetch_api_football_live_matches(session)])
    return [
        m for m in matches
        if is_fixture_followed(m) and match_lifecycle.is_live(m) and _live_fixture_is_trackable(m, now_utc)
    ]


def _live_fixture_is_trackable(match: dict, now_utc: datetime) -> bool:
    if match_lifecycle.should_track_fixture(match, now_utc):
        return True

    fixture_id = match_lifecycle.fixture_identity(match)
    if fixture_id is None:
        return False

    persisted = match_state.get_fixture_state(fixture_id)
    if not persisted:
        return False
    if persisted.get("last_status") in match_lifecycle.TERMINAL_STATUSES:
        return False
    if persisted.get("ft_announced") and persisted.get("memory_updated"):
        return False

    kickoff_raw = persisted.get("kickoff_utc")
    if not kickoff_raw:
        return False
    try:
        kickoff = parse_provider_utc(kickoff_raw)
    except (TypeError, ValueError):
        return False

    retention_hours = match_lifecycle.FOOTBALL_MATCH_LOOKBACK_HOURS()
    return now_utc.astimezone(timezone.utc) - kickoff <= timedelta(hours=retention_hours)


async def has_live_football(
    session: aiohttp.ClientSession,
    now_utc: datetime | None = None,
    relevant_matches: list[dict] | None = None,
) -> bool:
    return bool(await fetch_live(session, now_utc=now_utc, relevant_matches=relevant_matches))


async def fetch_finished_recent(session: aiohttp.ClientSession) -> list[dict]:
    """Recently terminal football fixtures visible inside the rolling lookup."""
    matches = await fetch_relevant_football(session, utc_now())
    return [m for m in matches if match_lifecycle.is_ft(m)]


async def fetch_fixture(session: aiohttp.ClientSession, fixture_id) -> dict | None:
    """
    Fetch a single fixture by ID. Used by FT recovery and fallback checks.
    Delegates to API-Football.
    """
    if api_client.is_quota_exceeded_today():
        return None
    return await api_client.fetch_fixture_by_id(session, fixture_id)

async def find_team(session: aiohttp.ClientSession, team_name: str) -> tuple | None:
    """(espn_team_id, default_league_slug, display_name) for a fan-typed team name, or None."""
    return await espn_client.search_team_espn(session, team_name, _TRACKED_SLUGS)


async def fetch_team_matches(
    session: aiohttp.ClientSession, team_name: str, *, upcoming: bool, limit: int = 5,
) -> tuple[str, list[dict]] | None:
    """
    A team's next (upcoming=True) or most recent (upcoming=False) matches, in every
    competition, using one ESPN request. Returns (team display name, matches) with the
    nearest match first, or None when the team is unknown or ESPN is unreachable.
    """
    team = await find_team(session, team_name)
    if not team:
        return None
    team_id, primary_slug, display_name = team
    matches = await espn_client.fetch_team_schedule_espn(session, team_id, fixtures=upcoming)
    if matches is None and primary_slug:
        matches = await espn_client.fetch_team_schedule_espn(session, team_id, fixtures=upcoming, slug=primary_slug)
    if matches is None:
        return None
    now_iso = utc_now().strftime("%Y-%m-%dT%H:%M")
    if upcoming:
        chosen = [
            m for m in matches
            if m["fixture"]["status"].get("state") == "pre" and (m["fixture"].get("date") or "") > now_iso
        ]
    else:
        chosen = [m for m in matches if m["fixture"]["status"].get("state") == "post"][::-1]
    for match in chosen:
        match["query_team_id"] = team_id
    return display_name, chosen[:limit]


async def fetch_next_match_for_team(session: aiohttp.ClientSession, team_name: str) -> dict | None:
    """A team's next fixture in any competition, or None when the team or fixture is not found."""
    result = await fetch_team_matches(session, team_name, upcoming=True, limit=1)
    return result[1][0] if result and result[1] else None


_TENNIS_LOOKBACK_CHUNK_DAYS = 30
_TENNIS_LOOKBACK_CHUNKS = 6
_TENNIS_LOOKAHEAD_DAYS = 14


async def fetch_tennis_rankings(session: aiohttp.ClientSession, tour: str) -> list[dict] | None:
    """Current ATP or WTA singles ranking, best first (any player, not only tracked ones)."""
    return await espn_tennis_client.fetch_rankings(session, tour.lower())


async def fetch_tennis_player(session: aiohttp.ClientSession, query: str, *, recent: int = 3) -> dict | None:
    """
    Ranking, profile, recent results and upcoming matches for any ranked player.
    Recent results are looked up a month at a time, going back up to six months, and
    only on the player's own tour. Returns None when no ranked player matches.
    """
    from utils.team_aliases import best_name_match

    rankings = []
    for tour in ("atp", "wta"):
        rankings += await espn_tennis_client.fetch_rankings(session, tour) or []
    name = best_name_match(query, [row["name"] for row in rankings])
    if not name:
        return None
    row = next(r for r in rankings if r["name"] == name)
    tour = row["tour"].lower()
    profile = await espn_tennis_client.fetch_player_profile(session, tour, row["id"]) if row["id"] else {}

    def plays(match: dict) -> bool:
        return name in (match.get("player_a"), match.get("player_b"))

    today = utc_now().date()
    finished, upcoming, live, complete = [], [], [], True
    end = today + timedelta(days=_TENNIS_LOOKAHEAD_DAYS)
    searched_from = today
    for chunk in range(_TENNIS_LOOKBACK_CHUNKS):
        start = (today if chunk == 0 else end) - timedelta(days=_TENNIS_LOOKBACK_CHUNK_DAYS)
        matches = await espn_tennis_client.fetch_singles_matches_in_range(
            session, tour, start.strftime("%Y%m%d"), end.strftime("%Y%m%d"),
        )
        if matches is None:
            complete = False
            break
        searched_from = start
        for match in filter(plays, matches):
            state = match.get("status", {}).get("state")
            (finished if state == "post" else live if state == "in" else upcoming).append(match)
        if len(finished) >= recent:
            break
        end = start - timedelta(days=1)
    finished.sort(key=lambda m: m.get("start_time") or "", reverse=True)
    upcoming.sort(key=lambda m: m.get("start_time") or "")
    return {
        "name": name,
        "tour": row["tour"],
        "rank": row["rank"],
        "points": row["points"],
        **profile,
        "live": live,
        "recent": finished[:recent],
        "upcoming": upcoming[:3],
        "searched_back_to": searched_from.isoformat(),
        "complete": complete,
    }


def _reset_enrich_state_for_today() -> None:
    global _enrich_attempted_date, _api_fixture_id_cache_date
    global _api_live_fixtures_cache, _api_live_fixtures_cache_ts
    global _enrich_api_call_count_date, _enrich_api_call_count
    global _enrich_budget_exhausted_logged_date
    today = get_bot_local_date_string()
    if _enrich_attempted_date != today:
        _enrich_retry_states.clear()
        _api_fixture_events_cache.clear()
        _api_fixture_id_negative_cache.clear()
        _api_fixture_id_prelink_negative_cache.clear()
        _best_known_events_by_espn_fixture.clear()
        _best_known_reuse_log_keys.clear()
        _api_live_fixtures_cache = None
        _api_live_fixtures_cache_ts = None
        _enrich_attempted_date = today
        _enrich_budget_exhausted_logged_date = None
    if _api_fixture_id_cache_date != today:
        _api_fixture_id_cache.clear()
        _api_fixture_id_cache_date = today
    if _enrich_api_call_count_date != today:
        _enrich_api_call_count = 0
        _enrich_api_call_count_date = today


def _consume_enrichment_api_call(call_label: str) -> bool:
    global _enrich_api_call_count, _enrich_budget_exhausted_logged_date

    _reset_enrich_state_for_today()
    if API_ENRICH_DAILY_CALL_BUDGET <= 0:
        if _enrich_budget_exhausted_logged_date != get_bot_local_date_string():
            logger.info("[Enrich] API-Football enrichment disabled: daily call budget is 0.")
            _enrich_budget_exhausted_logged_date = get_bot_local_date_string()
        return False

    if _enrich_api_call_count >= API_ENRICH_DAILY_CALL_BUDGET:
        if _enrich_budget_exhausted_logged_date != get_bot_local_date_string():
            logger.info(
                f"[Enrich] API-Football enrichment daily call budget exhausted "
                f"({_enrich_api_call_count}/{API_ENRICH_DAILY_CALL_BUDGET}); "
                f"skipping {call_label}."
            )
            _enrich_budget_exhausted_logged_date = get_bot_local_date_string()
        return False

    _enrich_api_call_count += 1
    logger.info(
        f"[Enrich] API-Football enrichment call "
        f"{_enrich_api_call_count}/{API_ENRICH_DAILY_CALL_BUDGET}: {call_label}."
    )
    return True


def _get_negative_api_fixture_mapping(espn_fixture_id: str, now_local: datetime) -> dict | None:
    negative = _api_fixture_id_negative_cache.get(espn_fixture_id)
    if not negative:
        return None

    expires_at = negative.get("expires_at")
    if expires_at is None or now_local >= expires_at:
        _api_fixture_id_negative_cache.pop(espn_fixture_id, None)
        return None

    return negative


def _remember_negative_api_fixture_mapping(espn_fixture_id: str, reason: str) -> None:
    if API_ENRICH_NEGATIVE_MAPPING_TTL_SEC <= 0:
        return

    expires_at = bot_now() + timedelta(seconds=API_ENRICH_NEGATIVE_MAPPING_TTL_SEC)
    _api_fixture_id_negative_cache[espn_fixture_id] = {
        "expires_at": expires_at,
        "reason": reason,
    }
    logger.info(
        f"[Enrich] Cached negative API-Football mapping for ESPN fixture "
        f"{espn_fixture_id} for {API_ENRICH_NEGATIVE_MAPPING_TTL_SEC}s: {reason}."
    )


def _get_negative_api_fixture_prelink(espn_fixture_id: str, now_local: datetime) -> dict | None:
    negative = _api_fixture_id_prelink_negative_cache.get(espn_fixture_id)
    if not negative:
        return None

    expires_at = negative.get("expires_at")
    if expires_at is None or now_local >= expires_at:
        _api_fixture_id_prelink_negative_cache.pop(espn_fixture_id, None)
        return None

    return negative


def _remember_negative_api_fixture_prelink(espn_fixture_id: str, reason: str) -> None:
    if API_ENRICH_NEGATIVE_MAPPING_TTL_SEC <= 0:
        return

    _api_fixture_id_prelink_negative_cache[espn_fixture_id] = {
        "expires_at": bot_now() + timedelta(seconds=API_ENRICH_NEGATIVE_MAPPING_TTL_SEC),
        "reason": reason,
    }
    logger.info(
        f"[Enrich] Cached negative API-Football live prelink for ESPN fixture "
        f"{espn_fixture_id} for {API_ENRICH_NEGATIVE_MAPPING_TTL_SEC}s: {reason}."
    )


def _normalize_fixture_name(value: str | None) -> str:
    text = unicodedata.normalize("NFKD", value or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-zA-Z0-9\s]", " ", text).lower()
    text = re.sub(r"\s+", " ", text).strip()

    aliases = {
        "internazionale": "inter",
        "internazionale milano": "inter",
        "inter milan": "inter",
        "fc internazionale milano": "inter",
        "ac milan": "milan",
        "a c milan": "milan",
    }
    if text in aliases:
        return aliases[text]

    removable_tokens = {
        "fc", "cf", "afc", "sc", "ac", "as", "ss", "us",
        "calcio", "club", "football", "soccer",
    }
    tokens = [token for token in text.split() if token not in removable_tokens]
    text = " ".join(tokens) or text
    text = PROVIDER_TEAM_ALIASES.get(text, text)
    return aliases.get(text, text)


def _canonical_team_signature(value: str | None) -> str:
    normalized = _normalize_fixture_name(value)
    return PROVIDER_TEAM_ALIASES.get(normalized, normalized)


def _cached_api_fixture_by_id(api_fixture_id: int | None) -> dict | None:
    if api_fixture_id is None or _api_live_fixtures_cache is None:
        return None
    for candidate in _api_live_fixtures_cache.get("response", []) or []:
        if str(candidate.get("fixture", {}).get("id")) == str(api_fixture_id):
            return candidate
    return None


def _api_fixture_team_id_map(api_fixture_id: int | None) -> dict[str, str]:
    api_fixture = _cached_api_fixture_by_id(api_fixture_id)
    if not api_fixture:
        return {}
    teams = api_fixture.get("teams", {}) or {}
    mapping: dict[str, str] = {}
    home_id = teams.get("home", {}).get("id")
    away_id = teams.get("away", {}).get("id")
    if home_id is not None:
        mapping[str(home_id)] = "home"
    if away_id is not None:
        mapping[str(away_id)] = "away"
    return mapping


def _canonicalize_event_team_for_match(
    event: dict,
    espn_match: dict,
    api_fixture_id: int | None = None,
) -> dict:
    event_team = event.get("team", {}) or {}
    teams = espn_match.get("teams", {}) or {}
    home = teams.get("home", {}) or {}
    away = teams.get("away", {}) or {}

    side = None
    event_team_id = event_team.get("id")
    if event_team_id is not None:
        side = _api_fixture_team_id_map(api_fixture_id).get(str(event_team_id))

    if side is None:
        event_name_sig = _canonical_team_signature(event_team.get("name"))
        if event_name_sig and event_name_sig == _canonical_team_signature(home.get("name")):
            side = "home"
        elif event_name_sig and event_name_sig == _canonical_team_signature(away.get("name")):
            side = "away"

    if side not in ("home", "away"):
        return event

    canonical_team = home if side == "home" else away
    canonicalized = deepcopy(event)
    canonicalized["team"] = {
        "id": canonical_team.get("id"),
        "name": canonical_team.get("name"),
    }
    return canonicalized


def _canonicalize_event_teams_for_match(
    events: list[dict],
    espn_match: dict,
    api_fixture_id: int | None = None,
) -> list[dict]:
    return [
        _canonicalize_event_team_for_match(event, espn_match, api_fixture_id)
        for event in events
    ]


def _name_similarity(left: str | None, right: str | None) -> float:
    norm_left = _normalize_fixture_name(left)
    norm_right = _normalize_fixture_name(right)
    return _normalized_name_similarity(norm_left, norm_right)


def _normalized_name_similarity(norm_left: str, norm_right: str) -> float:
    if not norm_left or not norm_right:
        return 0.0
    if norm_left == norm_right:
        return 1.0
    if norm_left in norm_right or norm_right in norm_left:
        return 0.92
    return SequenceMatcher(None, norm_left, norm_right).ratio()


def _espn_fixture_datetime(match: dict) -> datetime | None:
    raw_date = match.get("fixture", {}).get("date")
    if not raw_date:
        return None
    try:
        return datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
    except ValueError:
        return None


def _espn_fixture_date(match: dict) -> str:
    fixture_dt = _espn_fixture_datetime(match)
    if fixture_dt:
        if fixture_dt.tzinfo is None:
            return fixture_dt.date().isoformat()
        return fixture_dt.astimezone(bot_now().tzinfo).date().isoformat()
    raw_date = match.get("fixture", {}).get("date")
    if raw_date:
        return str(raw_date)[:10]
    return get_bot_local_date_string()


def _season_for_match(match: dict) -> int:
    fixture_dt = _espn_fixture_datetime(match)
    if fixture_dt is None:
        return get_current_season_year()
    return fixture_dt.year if fixture_dt.month >= 8 else fixture_dt.year - 1


def _candidate_time_delta_minutes(espn_dt: datetime | None, candidate: dict) -> float:
    if espn_dt is None:
        return 0.0
    raw_date = candidate.get("fixture", {}).get("date")
    if not raw_date:
        return 999999.0
    try:
        candidate_dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
    except ValueError:
        return 999999.0
    if candidate_dt.tzinfo is None and espn_dt.tzinfo is not None:
        candidate_dt = candidate_dt.replace(tzinfo=espn_dt.tzinfo)
    elif candidate_dt.tzinfo is not None and espn_dt.tzinfo is None:
        espn_dt = espn_dt.replace(tzinfo=candidate_dt.tzinfo)
    return abs((candidate_dt - espn_dt).total_seconds()) / 60


def _is_live_espn_match(match: dict) -> bool:
    return match_lifecycle.is_live(match)


def _goal_event_count(events: list) -> int:
    return sum(1 for e in events if is_counted_goal_event(e))


def _sanitize_goal_events_for_score(match: dict, context: str) -> dict:
    sanitized, pruned = prune_goal_events_to_score(match)
    if pruned:
        fixture_id = match_lifecycle.fixture_identity(match) or match.get("fixture", {}).get("id")
        goals = match.get("goals", {}) or {}
        logger.info(
            "[Enrich] Pruned %d surplus goal event(s) for fixture %s in %s "
            "to match accepted score %s-%s.",
            pruned,
            fixture_id,
            context,
            goals.get("home"),
            goals.get("away"),
        )
    return sanitized


def _event_score_key(match: dict) -> str | None:
    fixture_id = match_lifecycle.fixture_identity(match) or match.get("fixture", {}).get("id")
    if fixture_id is None:
        return None
    goals = match.get("goals", {}) or {}
    return f"{fixture_id}:{goals.get('home')}:{goals.get('away')}"


def _event_retry_state_key(match: dict, events: list | None = None) -> str | None:
    score_key = _event_score_key(match)
    if score_key is None:
        return None
    current_events = events if events is not None else match.get("events", [])
    return f"{score_key}:{len(current_events or [])}"


def _event_goal_gap(match: dict) -> tuple[int, int, int] | None:
    goals = match.get("goals", {}) or {}
    try:
        total_goals = int(goals.get("home", 0) or 0) + int(goals.get("away", 0) or 0)
    except (TypeError, ValueError):
        return None
    goal_events = _goal_event_count(match.get("events", []))
    return total_goals, goal_events, max(0, total_goals - goal_events)


def _annotate_event_completeness(match: dict, status: str, missing_goals: int, score_key: str | None) -> dict:
    annotated = {**match}
    annotated["_event_completeness"] = {
        "status": status,
        "missing_goals": int(missing_goals or 0),
        "score_key": score_key,
    }
    return annotated


def event_completeness_status(match: dict, memory_dir=None) -> dict:
    """
    Return display/reporting status for goal-event completeness.
    Warnings are shown only when this returns exhausted_missing.
    """
    match = _sanitize_goal_events_for_score(match, "event completeness")
    score_key = _event_score_key(match)
    gap = _event_goal_gap(match)
    if gap is None:
        return {"status": EVENTS_COMPLETE, "missing_goals": 0, "score_key": score_key}

    total_goals, goal_events, missing = gap
    if goal_events >= total_goals:
        return {"status": EVENTS_COMPLETE, "missing_goals": 0, "score_key": score_key}

    annotated = match.get("_event_completeness")
    if isinstance(annotated, dict) and annotated.get("score_key") == score_key:
        status = annotated.get("status")
        if status in _EVENT_COMPLETENESS_STATUSES:
            return {
                "status": status,
                "missing_goals": int(annotated.get("missing_goals") or missing),
                "score_key": score_key,
            }

    fixture_id = match_lifecycle.fixture_identity(match)
    if fixture_id and memory_dir is not None:
        persisted = match_state.get_fixture_state(fixture_id, memory_dir=memory_dir)
    elif fixture_id:
        persisted = match_state.get_fixture_state(fixture_id)
    else:
        persisted = None
    if (
        isinstance(persisted, dict)
        and persisted.get("event_completeness_key") == score_key
        and persisted.get("event_completeness_status") in _EVENT_COMPLETENESS_STATUSES
    ):
        return {
            "status": persisted["event_completeness_status"],
            "missing_goals": int(persisted.get("event_missing_goal_count") or missing),
            "score_key": score_key,
        }

    retry_key = _event_retry_state_key(match)
    retry_state = _enrich_retry_states.get(retry_key) if retry_key else None
    if retry_state and (retry_state.get("exhausted_missing") or retry_state.get("exhausted")):
        return {"status": EVENTS_EXHAUSTED_MISSING, "missing_goals": missing, "score_key": score_key}

    return {"status": EVENTS_PENDING_ENRICHMENT, "missing_goals": missing, "score_key": score_key}


def _event_int_time_value(event: dict, key: str, default: int = 0) -> int:
    try:
        return int(event.get("time", {}).get(key) or default)
    except (TypeError, ValueError):
        return default


def _event_player_signature(event: dict) -> tuple[str, ...]:
    normalized = _normalize_fixture_name(event.get("player", {}).get("name"))
    tokens = normalized.split()
    if len(tokens) >= 2:
        return (tokens[0][0], tokens[-1])
    return tuple(tokens)


def _goal_event_category(event: dict) -> str:
    detail = str(event.get("detail") or "").strip().lower()
    if "own goal" in detail:
        return "own_goal"
    if "penalty" in detail:
        return "penalty"
    return "normal"


def _event_record_quality(event: dict) -> tuple[int, int, int, int]:
    player_name = str(event.get("player", {}).get("name") or "").strip()
    normalized_player = _normalize_fixture_name(player_name)
    player_tokens = normalized_player.split()
    has_full_name = int(len(player_tokens) >= 2 and len(player_tokens[0]) > 1)
    has_player = int(bool(normalized_player and normalized_player not in {"n a", "unknown"}))
    has_team = int(bool(_normalize_fixture_name(event.get("team", {}).get("name"))))
    has_stoppage = int(event.get("time", {}).get("extra") not in (None, "", 0, "0"))
    return has_full_name, has_stoppage, has_player, has_team


def _event_quality(events: list) -> tuple[int, int, tuple[int, int, int, int], int]:
    goal_count = _goal_event_count(events)
    red_cards = sum(1 for e in events if e.get("type") == "Card" and e.get("detail") == "Red Card")
    metadata_quality = [0, 0, 0, 0]
    for event in events:
        for index, value in enumerate(_event_record_quality(event)):
            metadata_quality[index] += value
    return goal_count, red_cards, tuple(metadata_quality), len(events)


def _events_are_strictly_better(candidate_events: list, current_events: list) -> bool:
    return _event_quality(candidate_events) > _event_quality(current_events)


def _event_source_priority(source_label: str | None) -> int:
    if source_label == "ESPN":
        return 2
    if source_label and "API-Football" in source_label:
        return 1
    return 0


def _event_elapsed_value(event: dict) -> int:
    return _event_int_time_value(event, "elapsed", 9999)


def _event_sort_key(event: dict, match: dict) -> tuple:
    return (
        _event_elapsed_value(event),
        _event_int_time_value(event, "extra"),
        _event_identity(event, match),
    )


def _event_team_side_for_match(event: dict, match: dict) -> str:
    event_team = event.get("team", {}) or {}
    event_team_id = event_team.get("id")
    event_team_sig = _canonical_team_signature(event_team.get("name"))
    teams = match.get("teams", {}) or {}
    for side in ("home", "away"):
        team = teams.get(side, {}) or {}
        if event_team_id is not None and team.get("id") is not None and str(event_team_id) == str(team.get("id")):
            return side
        if event_team_sig and event_team_sig == _canonical_team_signature(team.get("name")):
            return side
    return ""


def _event_identity(event: dict, match: dict) -> tuple:
    player = _normalize_fixture_name(event.get("player", {}).get("name"))
    detail = str(event.get("detail") or "").strip().lower()
    return (
        _event_elapsed_value(event),
        _event_int_time_value(event, "extra"),
        _event_team_side_for_match(event, match),
        player,
        detail,
    )


def _cross_source_goal_duplicate(left: dict, right: dict, match: dict) -> bool:
    left_side = _event_team_side_for_match(left, match)
    right_side = _event_team_side_for_match(right, match)
    if not left_side or left_side != right_side:
        return False
    if _goal_event_category(left) != _goal_event_category(right):
        return False
    if not _event_player_signature(left) or _event_player_signature(left) != _event_player_signature(right):
        return False

    left_elapsed = _event_elapsed_value(left)
    right_elapsed = _event_elapsed_value(right)
    left_extra = _event_int_time_value(left, "extra")
    right_extra = _event_int_time_value(right, "extra")
    if left_extra or right_extra:
        return left_elapsed == right_elapsed and left_extra == right_extra
    return abs(left_elapsed - right_elapsed) <= 1


def _prefer_event_record(candidate: dict, candidate_priority: int, current: dict, current_priority: int) -> bool:
    return (_event_record_quality(candidate), candidate_priority) > (
        _event_record_quality(current),
        current_priority,
    )


def _merge_distinct_events(match: dict, event_sources: list[tuple[str, list]]) -> list:
    counted_goals: list[tuple[dict, int, int]] = []
    non_goals: list[dict] = []
    seen_non_goal_keys: set[tuple] = set()

    for source_index, (source_label, events) in enumerate(event_sources):
        source_priority = _event_source_priority(source_label)
        seen_source_goal_keys: set[tuple] = set()
        for event in events or []:
            if is_counted_goal_event(event):
                key = _event_identity(event, match)
                if key in seen_source_goal_keys:
                    continue
                seen_source_goal_keys.add(key)

                duplicate_index = next(
                    (
                        index
                        for index, (existing, existing_source_index, _) in enumerate(counted_goals)
                        if existing_source_index != source_index
                        and _cross_source_goal_duplicate(existing, event, match)
                    ),
                    None,
                )
                if duplicate_index is None:
                    counted_goals.append((event, source_index, source_priority))
                    continue

                existing, existing_source_index, existing_priority = counted_goals[duplicate_index]
                if _prefer_event_record(event, source_priority, existing, existing_priority):
                    counted_goals[duplicate_index] = (event, source_index, source_priority)
                continue

            key = (
                event.get("type"),
                event.get("detail"),
                _event_identity(event, match),
            )
            if key not in seen_non_goal_keys:
                non_goals.append(event)
                seen_non_goal_keys.add(key)

    goal_events = [event for event, _, _ in counted_goals]
    goal_events.sort(key=lambda event: _event_sort_key(event, match))
    return [*goal_events, *non_goals]


def _merged_goal_events_exceed_score(match: dict, events: list) -> bool:
    goals = match.get("goals", {}) or {}
    try:
        caps = {
            "home": int(goals.get("home", 0) or 0),
            "away": int(goals.get("away", 0) or 0),
        }
    except (TypeError, ValueError):
        return False

    side_counts = {"home": 0, "away": 0}
    unknown = 0
    for event in events:
        if not is_counted_goal_event(event):
            continue
        side = _event_team_side_for_match(event, match)
        if side in side_counts:
            side_counts[side] += 1
        else:
            unknown += 1
    return (
        side_counts["home"] > caps["home"]
        or side_counts["away"] > caps["away"]
        or side_counts["home"] + side_counts["away"] + unknown > caps["home"] + caps["away"]
    )


def _best_known_events_for_fixture(match: dict) -> list:
    fixture_id = str(match.get("fixture", {}).get("id") or "")
    if not fixture_id:
        return []
    best = _best_known_events_by_espn_fixture.get(fixture_id)
    if not best:
        return []
    return list(best.get("events", []) or [])


def _merge_complementary_partial_events(
    match: dict,
    enriched_events: list,
    total_goals: int,
    api_fixture_id: int | None,
    source_label: str,
) -> dict | None:
    current_events = match.get("events", []) or []
    best_events = _best_known_events_for_fixture(match)
    merged_events = _merge_distinct_events(
        match,
        [
            ("best-known events", best_events),
            ("ESPN", current_events),
            (source_label, enriched_events),
        ],
    )
    if _merged_goal_events_exceed_score(match, merged_events):
        fixture_id = match.get("fixture", {}).get("id")
        logger.info(
            "[Enrich] ESPN fixture %s: rejected complementary %s merge because "
            "semantic deduplication still exceeded the accepted score.",
            fixture_id,
            source_label,
        )
        return None
    merged_match = _sanitize_goal_events_for_score(
        {**match, "events": merged_events},
        f"{source_label} complementary merge",
    )
    merged_events = merged_match.get("events", [])
    merged_goals = _goal_event_count(merged_events)
    current_goals = _goal_event_count(current_events)
    enriched_goals = _goal_event_count(enriched_events)
    best_goals = _goal_event_count(best_events)
    best_source_goals = max(current_goals, enriched_goals, best_goals)

    if merged_goals <= best_source_goals:
        return None
    if abs(total_goals - merged_goals) >= abs(total_goals - best_source_goals):
        return None

    fixture_id = match.get("fixture", {}).get("id")
    logger.info(
        f"[Enrich] ESPN fixture {fixture_id}: merged complementary partial events "
        f"from best-known/current/{source_label} for API-Football fixture {api_fixture_id} "
        f"({merged_goals}/{total_goals} goals)."
    )
    _remember_best_known_events(
        merged_match,
        merged_events,
        total_goals,
        f"merged complementary {source_label}",
        api_fixture_id,
    )
    return merged_match


def _fresh_age_seconds(fetched_at: datetime | None, now_local: datetime) -> float | None:
    if fetched_at is None:
        return None
    return (now_local - fetched_at).total_seconds()


async def _get_api_football_live_payload(session: aiohttp.ClientSession) -> dict | None:
    global _api_live_fixtures_cache, _api_live_fixtures_cache_ts
    now_local = bot_now()
    age = _fresh_age_seconds(_api_live_fixtures_cache_ts, now_local)
    if (
        _api_live_fixtures_cache is not None
        and age is not None
        and age < API_LIVE_FIXTURES_CACHE_TTL_SEC
    ):
        logger.info(
            f"[Enrich] Using cached API-Football /fixtures?live=all payload "
            f"({age:.0f}s old)."
        )
        return _api_live_fixtures_cache

    if not _consume_enrichment_api_call("live fixture mapping payload"):
        return None

    logger.info("[Enrich] Requesting API-Football /fixtures?live=all for live fixture mapping.")
    payload = await api_client.fetch_live_fixtures_payload(session)
    if payload and isinstance(payload.get("response"), list):
        _api_live_fixtures_cache = payload
        _api_live_fixtures_cache_ts = now_local
        logger.info(
            f"[Enrich] Cached API-Football /fixtures?live=all payload with "
            f"{len(payload.get('response', []))} live fixture(s)."
        )
    return payload


def _get_cached_complete_fixture_events(
    api_fixture_id: int,
    total_goals: int,
    now_local: datetime,
) -> list | None:
    cached = _api_fixture_events_cache.get(api_fixture_id)
    if not cached:
        return None

    age = _fresh_age_seconds(cached.get("fetched_at"), now_local)
    if age is None or age >= API_FIXTURE_EVENTS_CACHE_TTL_SEC:
        logger.info(
            f"[Enrich] Cached events for API-Football fixture {api_fixture_id} "
            f"are stale; will refresh on the next allowed attempt."
        )
        return None

    events = cached.get("events", [])
    cached_goals = _goal_event_count(events)
    if cached_goals >= total_goals:
        logger.info(
            f"[Enrich] Using cached API-Football events for fixture {api_fixture_id} "
            f"({age:.0f}s old, {cached_goals}/{total_goals} goals)."
        )
        return events

    logger.info(
        f"[Enrich] Cached API-Football events for fixture {api_fixture_id} "
        f"are still incomplete ({cached_goals}/{total_goals} goals); "
        f"will refresh on the next allowed attempt."
    )
    return None


async def _fetch_fixture_events_for_enrichment(
    session: aiohttp.ClientSession,
    api_fixture_id: int,
    total_goals: int,
    espn_match: dict,
) -> tuple[list | None, bool]:
    now_local = bot_now()
    cached_events = _get_cached_complete_fixture_events(api_fixture_id, total_goals, now_local)
    if cached_events is not None:
        cached_events = _canonicalize_event_teams_for_match(cached_events, espn_match, api_fixture_id)
        return cached_events, True

    cached = _api_fixture_events_cache.get(api_fixture_id)
    if cached:
        age = _fresh_age_seconds(cached.get("fetched_at"), now_local)
        events = _canonicalize_event_teams_for_match(cached.get("events", []), espn_match, api_fixture_id)
        if (
            age is not None
            and age < API_ENRICH_INCOMPLETE_EVENTS_COOLDOWN_SEC
        ):
            logger.info(
                f"[Enrich] Cached API-Football events for fixture {api_fixture_id} "
                f"are incomplete ({_goal_event_count(events)}/{total_goals} goals) "
                f"but only {age:.0f}s old; waiting before another events request."
            )
            return None, True

    if not _consume_enrichment_api_call(f"fixture events for API-Football fixture {api_fixture_id}"):
        return None, False

    logger.info(f"[Enrich] Requesting API-Football events for fixture {api_fixture_id}.")
    payload = await api_client.fetch_fixture_events(session, api_fixture_id)
    if not payload:
        return None, False

    response = payload.get("response", [])
    if not isinstance(response, list):
        return None, False

    events = normalize_api_football_events(response)
    events = _canonicalize_event_teams_for_match(events, espn_match, api_fixture_id)
    _api_fixture_events_cache[api_fixture_id] = {
        "fetched_at": now_local,
        "events": events,
    }
    logger.info(
        f"[Enrich] Cached API-Football events for fixture {api_fixture_id} "
        f"({len(events)} event(s), {_goal_event_count(events)}/{total_goals} goals)."
    )
    return events, False


def _remember_best_known_events(
    match: dict,
    events: list,
    total_goals: int,
    source_label: str,
    api_fixture_id: int | None = None,
) -> None:
    fixture_id = str(match.get("fixture", {}).get("id") or "")
    if not fixture_id:
        return
    sanitized_match = _sanitize_goal_events_for_score({**match, "events": list(events)}, "best-known storage")
    events = sanitized_match.get("events", [])

    existing = _best_known_events_by_espn_fixture.get(fixture_id)
    existing_events = existing.get("events", []) if existing else []
    if existing:
        candidate_preference = (_event_quality(events), _event_source_priority(source_label))
        existing_preference = (
            _event_quality(existing_events),
            _event_source_priority(existing.get("source")),
        )
        if candidate_preference <= existing_preference:
            return

    _best_known_events_by_espn_fixture[fixture_id] = {
        "events": list(events),
        "goal_count": _goal_event_count(events),
        "event_count": len(events),
        "score_total_at_capture": total_goals,
        "source": source_label,
        "api_fixture_id": api_fixture_id,
        "updated_at": bot_now(),
    }
    api_part = f", API-Football fixture {api_fixture_id}" if api_fixture_id is not None else ""
    logger.info(
        f"[Enrich] Stored best-known events for ESPN fixture {fixture_id} "
        f"from {source_label}{api_part}: "
        f"{_goal_event_count(events)}/{total_goals} goals, {len(events)} event(s)."
    )


def _apply_best_known_events_if_better(match: dict, total_goals: int, goal_events: int) -> dict | None:
    fixture_id = str(match.get("fixture", {}).get("id") or "")
    if not fixture_id:
        return None

    best = _best_known_events_by_espn_fixture.get(fixture_id)
    if not best:
        return None

    current_events = match.get("events", [])
    best_events = best.get("events", [])
    best_match = _sanitize_goal_events_for_score({**match, "events": list(best_events)}, "best-known reuse")
    best_events = best_match.get("events", [])
    if _goal_event_count(best_events) > total_goals:
        return None
    if not _events_are_strictly_better(best_events, current_events):
        return None

    best_goal_count = _goal_event_count(best_events)
    source = best.get("source", "best-known events")
    reuse_log_key = (
        f"{fixture_id}:{source}:{best_goal_count}:{total_goals}:"
        f"{goal_events}:{len(current_events)}:{len(best_events)}"
    )
    if reuse_log_key not in _best_known_reuse_log_keys:
        logger.info(
            f"[Enrich] Reusing best-known enriched events for ESPN fixture {fixture_id} "
            f"from {source}: {best_goal_count}/{total_goals} goals vs ESPN's "
            f"{goal_events}/{total_goals}; preventing event-data downgrade."
        )
        _best_known_reuse_log_keys.add(reuse_log_key)
    return {**match, "events": list(best_events)}


def _merge_enriched_events_if_better(
    match: dict,
    enriched_events: list,
    total_goals: int,
    goal_events: int,
    api_fixture_id: int,
    source_label: str,
) -> dict | None:
    events = match.get("events", [])
    af_goals = _goal_event_count(enriched_events)
    fixture_id = match.get("fixture", {}).get("id")

    complementary = _merge_complementary_partial_events(
        match,
        enriched_events,
        total_goals,
        api_fixture_id,
        source_label,
    )
    if complementary is not None:
        return complementary

    if af_goals <= goal_events:
        logger.info(
            f"[Enrich] {source_label} for API-Football fixture {api_fixture_id} "
            f"has {af_goals} goal event(s) for ESPN fixture {fixture_id}; "
            f"ESPN has {goal_events}. Keeping ESPN events."
        )
        return None

    if abs(total_goals - af_goals) > abs(total_goals - goal_events):
        logger.info(
            f"[Enrich] {source_label} for API-Football fixture {api_fixture_id} "
            f"has {af_goals}/{total_goals} goal events, farther from the score "
            f"than ESPN's {goal_events}/{total_goals}. Keeping ESPN events."
        )
        return None

    enriched_match = _sanitize_goal_events_for_score({**match, "events": list(enriched_events)}, source_label)
    enriched_events = enriched_match.get("events", [])
    af_goals = _goal_event_count(enriched_events)

    espn_non_goal_events = [e for e in events if e.get("type") != "Goal"]
    api_non_goal_events = [e for e in enriched_events if e.get("type") != "Goal"]
    if espn_non_goal_events and not api_non_goal_events:
        enriched_events = [*enriched_events, *espn_non_goal_events]

    logger.info(
        f"[Enrich] ESPN fixture {fixture_id}: replaced/merged {len(events)} ESPN events "
        f"with {len(enriched_events)} event(s) from {source_label} "
        f"for API-Football fixture {api_fixture_id} ({af_goals}/{total_goals} goals)."
    )
    merged = _sanitize_goal_events_for_score({**match, "events": enriched_events}, f"{source_label} merge")
    _remember_best_known_events(merged, enriched_events, total_goals, source_label, api_fixture_id)
    return merged


def _match_api_fixture_candidate(
    espn_match: dict,
    candidates: list,
    league_id: int,
    max_delta_minutes: int = 120,
) -> tuple[int | None, float]:
    espn_home = espn_match.get("teams", {}).get("home", {}).get("name")
    espn_away = espn_match.get("teams", {}).get("away", {}).get("name")
    espn_home_norm = _normalize_fixture_name(espn_home)
    espn_away_norm = _normalize_fixture_name(espn_away)
    espn_dt = _espn_fixture_datetime(espn_match)

    best: tuple[float, dict] | None = None
    for candidate in candidates:
        candidate_id = candidate.get("fixture", {}).get("id")
        candidate_home = candidate.get("teams", {}).get("home", {}).get("name")
        candidate_away = candidate.get("teams", {}).get("away", {}).get("name")
        candidate_home_norm = _normalize_fixture_name(candidate_home)
        candidate_away_norm = _normalize_fixture_name(candidate_away)
        try:
            candidate_league_id = int(candidate.get("league", {}).get("id"))
        except (TypeError, ValueError):
            logger.debug(
                "[Enrich] API-Football mapping candidate fixture_id=%s league=%r "
                "espn='%s' vs '%s' candidate='%s' vs '%s' "
                "espn_norm='%s' vs '%s' candidate_norm='%s' vs '%s' "
                "home_score=0.00 away_score=0.00 confidence=0.00 reject_reason=invalid_league",
                candidate_id,
                candidate.get("league", {}).get("id"),
                espn_home,
                espn_away,
                candidate_home,
                candidate_away,
                espn_home_norm,
                espn_away_norm,
                candidate_home_norm,
                candidate_away_norm,
            )
            continue
        if candidate_league_id != league_id:
            logger.debug(
                "[Enrich] API-Football mapping candidate fixture_id=%s league=%s "
                "expected_league=%s espn='%s' vs '%s' candidate='%s' vs '%s' "
                "espn_norm='%s' vs '%s' candidate_norm='%s' vs '%s' "
                "home_score=0.00 away_score=0.00 confidence=0.00 reject_reason=league_mismatch",
                candidate_id,
                candidate_league_id,
                league_id,
                espn_home,
                espn_away,
                candidate_home,
                candidate_away,
                espn_home_norm,
                espn_away_norm,
                candidate_home_norm,
                candidate_away_norm,
            )
            continue

        delta_minutes = _candidate_time_delta_minutes(espn_dt, candidate)
        if delta_minutes > max_delta_minutes:
            logger.debug(
                "[Enrich] API-Football mapping candidate fixture_id=%s league=%s "
                "kickoff_delta=%.1f max_delta=%s espn='%s' vs '%s' candidate='%s' vs '%s' "
                "espn_norm='%s' vs '%s' candidate_norm='%s' vs '%s' "
                "home_score=0.00 away_score=0.00 confidence=0.00 reject_reason=kickoff_delta",
                candidate_id,
                candidate_league_id,
                delta_minutes,
                max_delta_minutes,
                espn_home,
                espn_away,
                candidate_home,
                candidate_away,
                espn_home_norm,
                espn_away_norm,
                candidate_home_norm,
                candidate_away_norm,
            )
            continue

        home_score = _normalized_name_similarity(espn_home_norm, candidate_home_norm)
        away_score = _normalized_name_similarity(espn_away_norm, candidate_away_norm)
        average_name_score = (home_score + away_score) / 2
        time_score = max(0.0, 1.0 - (delta_minutes / max_delta_minutes))
        confidence = (average_name_score * 0.8) + (time_score * 0.2)
        if home_score < 0.70 or away_score < 0.70:
            logger.debug(
                "[Enrich] API-Football mapping candidate fixture_id=%s league=%s "
                "kickoff_delta=%.1f espn='%s' vs '%s' candidate='%s' vs '%s' "
                "espn_norm='%s' vs '%s' candidate_norm='%s' vs '%s' "
                "home_score=%.2f away_score=%.2f confidence=%.2f reject_reason=name_similarity",
                candidate_id,
                candidate_league_id,
                delta_minutes,
                espn_home,
                espn_away,
                candidate_home,
                candidate_away,
                espn_home_norm,
                espn_away_norm,
                candidate_home_norm,
                candidate_away_norm,
                home_score,
                away_score,
                confidence,
            )
            continue

        logger.debug(
            "[Enrich] API-Football mapping candidate fixture_id=%s league=%s "
            "kickoff_delta=%.1f espn='%s' vs '%s' candidate='%s' vs '%s' "
            "espn_norm='%s' vs '%s' candidate_norm='%s' vs '%s' "
            "home_score=%.2f away_score=%.2f confidence=%.2f reject_reason=none",
            candidate_id,
            candidate_league_id,
            delta_minutes,
            espn_home,
            espn_away,
            candidate_home,
            candidate_away,
            espn_home_norm,
            espn_away_norm,
            candidate_home_norm,
            candidate_away_norm,
            home_score,
            away_score,
            confidence,
        )
        if best is None or confidence > best[0]:
            best = (confidence, candidate)

    if best is None:
        return None, 0.0
    if best[0] < 0.78:
        logger.debug(
            "[Enrich] API-Football mapping best candidate fixture_id=%s confidence=%.2f "
            "reject_reason=confidence_threshold",
            best[1].get("fixture", {}).get("id"),
            best[0],
        )
        return None, 0.0

    api_fixture_id = best[1].get("fixture", {}).get("id")
    try:
        return int(api_fixture_id), best[0]
    except (TypeError, ValueError):
        return None, best[0]


async def _resolve_live_api_football_fixture_id(
    session: aiohttp.ClientSession,
    espn_match: dict,
    espn_fixture_id: str,
    league_id: int,
) -> int | None:
    payload = await _get_api_football_live_payload(session)
    if payload is None:
        logger.info(
            f"[Enrich] Cannot resolve live API-Football fixture for ESPN fixture "
            f"{espn_fixture_id}: live mapping payload unavailable."
        )
        return None

    candidates = payload.get("response", []) if payload else []
    if not isinstance(candidates, list) or not candidates:
        _remember_negative_api_fixture_mapping(espn_fixture_id, "live feed returned no candidates")
        logger.info(
            f"[Enrich] No API-Football live fixture candidates for ESPN fixture "
            f"{espn_fixture_id}; /fixtures?live=all returned no live fixtures."
        )
        return None

    api_fixture_id, confidence = _match_api_fixture_candidate(espn_match, candidates, league_id)
    if api_fixture_id is None:
        home = espn_match.get("teams", {}).get("home", {}).get("name")
        away = espn_match.get("teams", {}).get("away", {}).get("name")
        _remember_negative_api_fixture_mapping(espn_fixture_id, "no confident live mapping")
        logger.info(
            f"[Enrich] No confident API-Football live mapping for ESPN fixture "
            f"{espn_fixture_id} ({home} vs {away}, league {league_id})."
        )
        return None

    _remember_api_fixture_mapping(espn_fixture_id, api_fixture_id)
    logger.info(
        f"[Enrich] Mapped ESPN fixture {espn_fixture_id} -> API-Football live fixture "
        f"{api_fixture_id} (confidence {confidence:.2f})"
    )
    return api_fixture_id


async def prelink_live_api_football_fixture(session: aiohttp.ClientSession, espn_match: dict) -> int | None:
    """
    Opportunistically store the API-Football ID for a live ESPN fixture.

    This is identity-only preparation for later enrichment. It never fetches
    API-Football events and keeps a separate negative cache so a failed live
    prelink does not block the normal enrichment resolver's date lookup.
    """
    _reset_enrich_state_for_today()

    provider = espn_match.get("provider") or espn_match.get("source")
    if provider and provider != "espn":
        return None
    if not _is_live_espn_match(espn_match):
        return None

    espn_fixture_id = str(espn_match.get("fixture", {}).get("id") or "")
    if not espn_fixture_id:
        return None

    cached_api_fixture_id = _api_fixture_id_cache.get(espn_fixture_id)
    if cached_api_fixture_id is not None:
        return cached_api_fixture_id

    persisted_api_fixture_id = match_state.get_provider_fixture_id(espn_fixture_id, "api_football")
    if persisted_api_fixture_id is not None:
        try:
            api_fixture_id = int(persisted_api_fixture_id)
        except (TypeError, ValueError):
            logger.warning(
                "[Enrich] Ignoring invalid persisted API-Football live prelink: "
                "ESPN fixture %s -> %s",
                espn_fixture_id,
                persisted_api_fixture_id,
            )
        else:
            _api_fixture_id_cache[espn_fixture_id] = api_fixture_id
            return api_fixture_id

    now_local = bot_now()
    negative = _get_negative_api_fixture_prelink(espn_fixture_id, now_local)
    if negative is not None:
        return None

    try:
        league_id = int(espn_match.get("league", {}).get("id"))
    except (TypeError, ValueError):
        _remember_negative_api_fixture_prelink(espn_fixture_id, "league ID missing")
        return None
    if league_id not in LEAGUE_SLUG_MAP:
        return None

    payload = await _get_api_football_live_payload(session)
    if payload is None:
        _remember_negative_api_fixture_prelink(espn_fixture_id, "live payload unavailable")
        return None

    candidates = payload.get("response", []) if payload else []
    if not isinstance(candidates, list) or not candidates:
        _remember_negative_api_fixture_prelink(espn_fixture_id, "live feed returned no candidates")
        return None

    api_fixture_id, confidence = _match_api_fixture_candidate(espn_match, candidates, league_id)
    if api_fixture_id is None:
        _remember_negative_api_fixture_prelink(espn_fixture_id, "no confident live mapping")
        return None

    _remember_api_fixture_mapping(espn_fixture_id, api_fixture_id)
    logger.info(
        f"[Enrich] Prelinked ESPN fixture {espn_fixture_id} -> API-Football live fixture "
        f"{api_fixture_id} (confidence {confidence:.2f})"
    )
    return api_fixture_id


async def resolve_api_football_fixture_id(session: aiohttp.ClientSession, espn_match: dict) -> int | None:
    """
    Map an ESPN fixture ID to API-Football's fixture ID using date, league,
    team names, and kickoff proximity. The ESPN ID is only a cache key.
    """
    _reset_enrich_state_for_today()

    espn_fixture_id = str(espn_match.get("fixture", {}).get("id") or "")
    if not espn_fixture_id:
        logger.info("[Enrich] Cannot resolve API-Football fixture ID: ESPN fixture ID missing.")
        return None
    if espn_fixture_id in _api_fixture_id_cache:
        logger.info(
            f"[Enrich] Using cached ESPN -> API-Football fixture mapping: "
            f"{espn_fixture_id} -> {_api_fixture_id_cache[espn_fixture_id]}"
        )
        _remember_api_fixture_mapping(espn_fixture_id, _api_fixture_id_cache[espn_fixture_id])
        return _api_fixture_id_cache[espn_fixture_id]

    persisted_api_fixture_id = match_state.get_provider_fixture_id(espn_fixture_id, "api_football")
    if persisted_api_fixture_id is not None:
        try:
            api_fixture_id = int(persisted_api_fixture_id)
        except (TypeError, ValueError):
            logger.warning(
                "[Enrich] Ignoring invalid persisted API-Football fixture mapping: "
                "ESPN fixture %s -> %s",
                espn_fixture_id,
                persisted_api_fixture_id,
            )
        else:
            logger.info(
                f"[Enrich] Using persisted ESPN -> API-Football fixture mapping: "
                f"{espn_fixture_id} -> {api_fixture_id}"
            )
            _remember_api_fixture_mapping(espn_fixture_id, api_fixture_id)
            return api_fixture_id

    now_local = bot_now()
    negative_mapping = _get_negative_api_fixture_mapping(espn_fixture_id, now_local)
    if negative_mapping is not None:
        expires_at = negative_mapping.get("expires_at")
        age_left = _fresh_age_seconds(now_local, expires_at) if expires_at else None
        suffix = f" ({age_left:.0f}s left)" if age_left is not None else ""
        logger.info(
            f"[Enrich] Skipping API-Football mapping for ESPN fixture "
            f"{espn_fixture_id}: cached negative mapping{suffix}."
        )
        return None

    try:
        league_id = int(espn_match.get("league", {}).get("id"))
    except (TypeError, ValueError):
        logger.info(f"[Enrich] Cannot resolve API-Football fixture for ESPN fixture {espn_fixture_id}: league ID missing.")
        return None

    if _is_live_espn_match(espn_match):
        return await _resolve_live_api_football_fixture_id(session, espn_match, espn_fixture_id, league_id)

    match_date = _espn_fixture_date(espn_match)
    season = _season_for_match(espn_match)
    url = (
        "https://v3.football.api-sports.io/fixtures"
        f"?date={match_date}&league={league_id}&season={season}"
    )
    if not _consume_enrichment_api_call(
        f"fixture mapping lookup for ESPN fixture {espn_fixture_id}"
    ):
        return None

    payload = await api_client._make_request(session, url)
    candidates = payload.get("response", []) if payload else []
    if not isinstance(candidates, list) or not candidates:
        _remember_negative_api_fixture_mapping(espn_fixture_id, "date/league lookup returned no candidates")
        logger.info(
            f"[Enrich] No API-Football fixture candidates for ESPN fixture "
            f"{espn_fixture_id} on {match_date} league {league_id}."
        )
        return None

    api_fixture_id, confidence = _match_api_fixture_candidate(espn_match, candidates, league_id)
    if api_fixture_id is None:
        espn_home = espn_match.get("teams", {}).get("home", {}).get("name")
        espn_away = espn_match.get("teams", {}).get("away", {}).get("name")
        _remember_negative_api_fixture_mapping(espn_fixture_id, "no confident date/league mapping")
        logger.info(
            f"[Enrich] No confident API-Football mapping for ESPN fixture "
            f"{espn_fixture_id} ({espn_home} vs {espn_away}, league {league_id})."
        )
        return None

    _remember_api_fixture_mapping(espn_fixture_id, api_fixture_id)
    logger.info(
        f"[Enrich] Mapped ESPN fixture {espn_fixture_id} -> API-Football fixture "
        f"{api_fixture_id} (confidence {confidence:.2f})"
    )
    return api_fixture_id


# Red cards ESPN sends without a name (coaches and bench staff), named from API-Football.
RED_CARD_NAME_RECHECK_SEC = 600
_red_card_names: dict[str, dict] = {}


def _is_nameless_red_card(event: dict) -> bool:
    return (
        event.get("type") == "Card"
        and event.get("detail") == "Red Card"
        and ((event.get("player") or {}).get("name") or "").strip().lower() in MISSING_PLAYER_NAMES
    )


def _named_red_cards_by_team(events: list[dict]) -> dict[str, list[str]]:
    names: dict[str, list[str]] = {}
    for event in events:
        if event.get("type") == "Card" and event.get("detail") == "Red Card" and not _is_nameless_red_card(event):
            names.setdefault((event.get("team") or {}).get("name") or "", []).append(event["player"]["name"])
    return names


async def _api_red_card_names(session: aiohttp.ClientSession, match: dict) -> dict[str, list[str]] | None:
    """Named red cards per ESPN team name from API-Football, or None when it could not be asked."""
    if api_client.is_quota_exceeded_today():
        return None
    api_fixture_id = await resolve_api_football_fixture_id(session, match)
    if api_fixture_id is None:
        return None
    raw = (_cached_api_fixture_by_id(api_fixture_id) or {}).get("events")
    names = {}
    if raw:  # the live payload already carries events: no extra call
        names = _named_red_cards_by_team(
            _canonicalize_event_teams_for_match(normalize_api_football_events(raw), match, api_fixture_id)
        )
    if not names:
        if not _consume_enrichment_api_call(f"red card names for API-Football fixture {api_fixture_id}"):
            return None
        payload = await api_client.fetch_fixture_events(session, api_fixture_id)
        response = (payload or {}).get("response")
        if not isinstance(response, list):
            return None
        names = _named_red_cards_by_team(
            _canonicalize_event_teams_for_match(normalize_api_football_events(response), match, api_fixture_id)
        )
    return names


async def _fill_red_card_names(session: aiohttp.ClientSession, match: dict) -> dict:
    """
    ESPN records a red card for a coach or bench member with only the team. Borrow
    the name from API-Football (asked at most every 10 minutes per match), keeping
    ESPN's minute; API-Football times bench cards oddly (e.g. minute -5).
    """
    events = match.get("events") or []
    if not any(_is_nameless_red_card(e) for e in events):
        return match
    fixture_id = str(match.get("fixture", {}).get("id") or "")
    if not fixture_id:
        return match
    now_local = bot_now()
    state = _red_card_names.get(fixture_id)
    stale = state is None or (now_local - state["checked_at"]).total_seconds() >= RED_CARD_NAME_RECHECK_SEC
    if stale and not (state and state["complete"]):
        try:
            names = await _api_red_card_names(session, match)
        except Exception as e:
            logger.warning("[Enrich] Red card name lookup failed for fixture %s: %s", fixture_id, e)
            names = None
        if len(_red_card_names) > 200:
            _red_card_names.clear()
        state = {"names": names or (state or {}).get("names", {}), "checked_at": now_local, "complete": False,
                 "logged": (state or {}).get("logged", set())}
        _red_card_names[fixture_id] = state
    if not state or not state["names"]:
        return match

    already_named = _named_red_cards_by_team(events)
    available = {
        team: [n for n in names if n not in already_named.get(team, [])]
        for team, names in state["names"].items()
    }
    filled, missing_left = [], 0
    for event in events:
        if _is_nameless_red_card(event):
            team = (event.get("team") or {}).get("name") or ""
            if available.get(team):
                name = available[team].pop(0)
                event = deepcopy(event)
                event["player"] = {**(event.get("player") or {}), "name": name}
                if name not in state["logged"]:
                    state["logged"].add(name)
                    logger.info("[Enrich] Named red card for fixture %s from API-Football: %s (%s).", fixture_id, name, team)
            else:
                missing_left += 1
        filled.append(event)
    state["complete"] = missing_left == 0
    return {**match, "events": filled}


async def enrich_fixture_events(session: aiohttp.ClientSession, match: dict) -> dict:
    """
    Complete a match's events: missing goal scorers (see _enrich_goal_events), then
    red cards ESPN sends without a name.
    """
    enriched = await _enrich_goal_events(session, match)
    return await _fill_red_card_names(session, enriched)


async def _enrich_goal_events(session: aiohttp.ClientSession, match: dict) -> dict:
    """
    If ESPN event data is incomplete (goal count < score total), fetch events
    from API-Football and return a copy of the match with more complete events.
    Returns the original match unchanged if data is complete or on any error.
    """
    match = _sanitize_goal_events_for_score(match, "provider snapshot")
    goals = match.get("goals", {})
    events = match.get("events", [])

    try:
        total_goals = int(goals.get("home", 0) or 0) + int(goals.get("away", 0) or 0)
        goal_events = _goal_event_count(events)
        missing = max(0, total_goals - goal_events)
    except (TypeError, ValueError):
        return match

    fixture_id = match.get("fixture", {}).get("id")
    if not fixture_id:
        return match
    score_key = _event_score_key(match)

    global _enrich_attempted_date, _enrich_tick_key, _enrich_tick_count
    _reset_enrich_state_for_today()
    now_local = bot_now()

    if goal_events >= total_goals:
        best_known = _apply_best_known_events_if_better(match, total_goals, goal_events)
        if best_known is not None:
            return _annotate_event_completeness(best_known, EVENTS_COMPLETE, 0, _event_score_key(best_known))
        _remember_best_known_events(match, events, total_goals, "ESPN")
        return _annotate_event_completeness(match, EVENTS_COMPLETE, 0, score_key)

    best_known = _apply_best_known_events_if_better(match, total_goals, goal_events)
    if best_known is not None:
        match = best_known
        events = match.get("events", [])
        goal_events = _goal_event_count(events)
        if goal_events >= total_goals:
            return _annotate_event_completeness(match, EVENTS_COMPLETE, 0, _event_score_key(match))

    complementary = _merge_complementary_partial_events(
        match,
        [],
        total_goals,
        None,
        "best-known events",
    )
    if complementary is not None:
        match = complementary
        events = match.get("events", [])
        goal_events = _goal_event_count(events)
        missing = max(0, total_goals - goal_events)
        score_key = _event_score_key(match)
        if goal_events >= total_goals:
            return _annotate_event_completeness(match, EVENTS_COMPLETE, 0, score_key)

    cached_api_fixture_id = _api_fixture_id_cache.get(str(fixture_id))
    if cached_api_fixture_id is not None:
        cached_events = _get_cached_complete_fixture_events(
            cached_api_fixture_id,
            total_goals,
            now_local,
        )
        if cached_events is not None:
            cached_events = _canonicalize_event_teams_for_match(cached_events, match, cached_api_fixture_id)
            merged = _merge_enriched_events_if_better(
                match,
                cached_events,
                total_goals,
                goal_events,
                cached_api_fixture_id,
                "cached API-Football events",
            )
            if merged is not None:
                return _annotate_event_completeness(merged, EVENTS_COMPLETE, 0, _event_score_key(merged))

    enrich_state = _event_retry_state_key(match, events)
    retry_state = _enrich_retry_states.get(enrich_state)
    if retry_state is None:
        first_retry_delay = max(API_ENRICH_GRACE_SEC, API_ENRICH_RETRY_DELAYS_SEC[0])
        retry_state = {
            "first_seen": now_local,
            "attempt_count": 0,
            "last_attempt_at": None,
            "exhausted": False,
        }
        _enrich_retry_states[enrich_state] = retry_state
        logger.info(
            f"[Enrich] Fixture {fixture_id} has {missing} missing goal event(s); "
            f"first retry in {first_retry_delay}s."
        )
        return _annotate_event_completeness(match, EVENTS_PENDING_ENRICHMENT, missing, score_key)

    if retry_state.get("exhausted_missing") or retry_state.get("exhausted"):
        return _annotate_event_completeness(match, EVENTS_EXHAUSTED_MISSING, missing, score_key)

    attempt_count = int(retry_state.get("attempt_count", 0))
    if attempt_count >= len(API_ENRICH_RETRY_DELAYS_SEC):
        retry_state["exhausted_missing"] = True
        return _annotate_event_completeness(match, EVENTS_EXHAUSTED_MISSING, missing, score_key)

    first_seen = retry_state.get("first_seen") or now_local
    required_delay = max(API_ENRICH_GRACE_SEC, API_ENRICH_RETRY_DELAYS_SEC[attempt_count])
    if (now_local - first_seen).total_seconds() < required_delay:
        return _annotate_event_completeness(match, EVENTS_PENDING_ENRICHMENT, missing, score_key)

    tick_key = now_local.strftime("%Y%m%d%H%M")
    if _enrich_tick_key != tick_key:
        _enrich_tick_key = tick_key
        _enrich_tick_count = 0
    if _enrich_tick_count >= API_ENRICH_MAX_CALLS_PER_TICK:
        logger.info(
            f"[Enrich] Skipping fixture {fixture_id}: per-tick cap "
            f"{API_ENRICH_MAX_CALLS_PER_TICK} reached."
        )
        return _annotate_event_completeness(match, EVENTS_PENDING_ENRICHMENT, missing, score_key)

    if api_client.is_quota_exceeded_today():
        return _annotate_event_completeness(match, EVENTS_PENDING_ENRICHMENT, missing, score_key)

    _enrich_tick_count += 1
    retry_state["attempt_count"] = attempt_count + 1
    retry_state["last_attempt_at"] = now_local

    try:
        api_fixture_id = await resolve_api_football_fixture_id(session, match)
        if api_fixture_id is None:
            logger.info(
                f"[Enrich] Skipping enrichment for ESPN fixture {fixture_id}: "
                f"no API-Football fixture mapping exists."
            )
            if attempt_count + 1 >= len(API_ENRICH_RETRY_DELAYS_SEC):
                retry_state["exhausted_missing"] = True
                return _annotate_event_completeness(match, EVENTS_EXHAUSTED_MISSING, missing, score_key)
            return _annotate_event_completeness(match, EVENTS_PENDING_ENRICHMENT, missing, score_key)

        logger.info(
            f"[Enrich] Loading API-Football events for mapped fixture "
            f"{api_fixture_id} (ESPN fixture {fixture_id}; {missing} missing goal(s))"
        )
        enriched_events, from_cache = await _fetch_fixture_events_for_enrichment(
            session,
            api_fixture_id,
            total_goals,
            match,
        )
        if enriched_events is None:
            if not from_cache and attempt_count + 1 >= len(API_ENRICH_RETRY_DELAYS_SEC):
                retry_state["exhausted_missing"] = True
                return _annotate_event_completeness(match, EVENTS_EXHAUSTED_MISSING, missing, score_key)
            return _annotate_event_completeness(match, EVENTS_PENDING_ENRICHMENT, missing, score_key)

        source_label = "cached API-Football events" if from_cache else "API-Football events"
        merged = _merge_enriched_events_if_better(
            match,
            enriched_events,
            total_goals,
            goal_events,
            api_fixture_id,
            source_label,
        )
        if merged is not None:
            merged_goal_events = _goal_event_count(merged.get("events", []))
            merged_score_key = _event_score_key(merged)
            if merged_goal_events >= total_goals:
                retry_state["exhausted"] = True
                return _annotate_event_completeness(merged, EVENTS_COMPLETE, 0, merged_score_key)
            merged_missing = max(0, total_goals - merged_goal_events)
            if attempt_count + 1 >= len(API_ENRICH_RETRY_DELAYS_SEC):
                retry_state["exhausted_missing"] = True
                return _annotate_event_completeness(
                    merged,
                    EVENTS_EXHAUSTED_MISSING,
                    merged_missing,
                    merged_score_key,
                )
            return _annotate_event_completeness(
                merged,
                EVENTS_PENDING_ENRICHMENT,
                merged_missing,
                merged_score_key,
            )

        if attempt_count + 1 >= len(API_ENRICH_RETRY_DELAYS_SEC):
            retry_state["exhausted_missing"] = True
            return _annotate_event_completeness(match, EVENTS_EXHAUSTED_MISSING, missing, score_key)
        return _annotate_event_completeness(match, EVENTS_PENDING_ENRICHMENT, missing, score_key)
    except Exception as e:
        logger.warning(f"[Enrich] Failed to enrich ESPN fixture {fixture_id}: {e}")
        return _annotate_event_completeness(match, EVENTS_PENDING_ENRICHMENT, missing, score_key)


async def enrich_fixtures(session: aiohttp.ClientSession, fixtures: list) -> list:
    """
    Batch-enrich a list of fixtures concurrently.
    Only makes API-Football calls for fixtures where ESPN event data is incomplete.
    """
    return list(await asyncio.gather(
        *(enrich_fixture_events(session, m) for m in fixtures)
    ))


def _reset_tennis_stats_if_needed() -> None:
    global _tennis_stats_date
    today = get_bot_local_date_string()
    if _tennis_stats_date == today:
        return
    _tennis_stats_date = today
    for key in _tennis_stats:
        _tennis_stats[key] = 0


def _record_tennis_source_results(
    refresh_type: str,
    results: list[espn_tennis_client.TennisSourceResult],
) -> None:
    global _tennis_last_success_ts
    _reset_tennis_stats_if_needed()
    _tennis_stats[refresh_type] += len(results)
    _tennis_stats["total"] += len(results)
    for result in results:
        if result.ok:
            _tennis_stats["successful"] += 1
            _tennis_last_success_ts = utc_now()
        elif result.error_kind == "timeout":
            _tennis_stats["timeout"] += 1
        elif result.error_kind == "http":
            _tennis_stats["http_error"] += 1
        else:
            _tennis_stats["other_error"] += 1


def get_tennis_status() -> dict:
    """Return process-local, daily-reset ESPN tennis endpoint metrics."""
    _reset_tennis_stats_if_needed()
    return {
        "counter_period": "local_day_or_process_restart",
        "counter_date": _tennis_stats_date,
        "requests": dict(_tennis_stats),
        "last_success_utc": _tennis_last_success_ts.isoformat() if _tennis_last_success_ts else None,
        "last_discovery_utc": _tennis_last_discovery_ts.isoformat() if _tennis_last_discovery_ts else None,
        "cached_sources": len(_tennis_source_cache),
    }


def _tennis_full_sources(now: datetime) -> list[tuple[str, str | None]]:
    base_day = now.date()
    date_params: list[str | None] = [
        None,
        (base_day - timedelta(days=1)).strftime("%Y%m%d"),
        base_day.strftime("%Y%m%d"),
        (base_day + timedelta(days=1)).strftime("%Y%m%d"),
    ]
    return [
        (tour, date_str)
        for tour in espn_tennis_client.ESPN_TENNIS_TOURS
        for date_str in date_params
    ]


def _tennis_target_sources(matches: list[dict]) -> list[tuple[str, str | None]]:
    sources: list[tuple[str, str | None]] = []
    for match in matches:
        tour = str(match.get("tour") or "").lower()
        if tour not in espn_tennis_client.ESPN_TENNIS_TOURS:
            continue
        start = _match_dt_bot_tz(match.get("start_time"))
        if start is None:
            continue
        sources.append((tour, start.strftime("%Y%m%d")))
    return list(dict.fromkeys(sources))


def _merge_tennis_source_cache(now: datetime) -> list[dict]:
    stale_after = timedelta(seconds=2 * TENNIS_FULL_DISCOVERY_INTERVAL_SEC)
    stale_keys = [
        key for key, cached in _tennis_source_cache.items()
        if now - cached["fetched_at"] > stale_after
    ]
    for key in stale_keys:
        _tennis_source_cache.pop(key, None)

    deduped: dict[str, dict] = {}
    for cached in _tennis_source_cache.values():
        for match in cached["matches"]:
            key = _tennis_identity_key(match)
            existing = deduped.get(key)
            if existing is None or tennis_record_preference(match) > tennis_record_preference(existing):
                deduped[key] = match

    merged_matches = []
    for key, match in deduped.items():
        merged = dict(match)
        merged["canonical_id"] = key
        merged_matches.append(merged)
    merged_matches.sort(key=lambda item: item.get("start_time") or "")
    return merged_matches


async def _get_cached_tennis_scoreboard(
    session: aiohttp.ClientSession,
    *,
    force_full: bool = False,
) -> list[dict]:
    """
    Returns tracked tennis matches from a rolling window around today.
    Cached for TENNIS_CACHE_TTL_SEC seconds; invalidated at configured local midnight.
    """
    global _tennis_cache, _tennis_cache_date, _tennis_cache_ts, _tennis_last_discovery_ts

    today = get_bot_local_date_string()
    now = bot_now()
    discovery_due = (
        force_full
        or _tennis_last_discovery_ts is None
        or (now - _tennis_last_discovery_ts).total_seconds() >= TENNIS_FULL_DISCOVERY_INTERVAL_SEC
    )

    if (
        not force_full
        and not discovery_due
        and _tennis_cache_date == today
        and _tennis_cache_ts is not None
        and (now - _tennis_cache_ts).total_seconds() < TENNIS_CACHE_TTL_SEC
    ):
        return _tennis_cache

    sources = _tennis_full_sources(now) if discovery_due else _tennis_target_sources(_tennis_cache)
    refresh_type = "discovery" if discovery_due else "targeted"

    if sources:
        results = await espn_tennis_client.fetch_tennis_sources(session, sources)
        _record_tennis_source_results(refresh_type, results)
        for result in results:
            if result.ok:
                _tennis_source_cache[(result.tour, result.date_str)] = {
                    "matches": list(result.matches),
                    "fetched_at": now,
                }
        if discovery_due:
            _tennis_last_discovery_ts = now.astimezone(timezone.utc)

    _tennis_cache = _merge_tennis_source_cache(now)
    _tennis_cache_date = today
    _tennis_cache_ts = now
    logger.info(
        "[APIProvider] Tennis %s refresh: %d endpoint(s), %d tracked match(es).",
        refresh_type,
        len(sources),
        len(_tennis_cache),
    )
    return _tennis_cache


async def fetch_tennis_day(
    session: aiohttp.ClientSession,
    *,
    force_full: bool = False,
) -> list[dict]:
    """Tracked tennis matches from the rolling ESPN ATP/WTA scoreboard window."""
    return await _get_cached_tennis_scoreboard(session, force_full=force_full)


async def fetch_upcoming_tennis_schedule(session: aiohttp.ClientSession, now_utc: datetime | None = None) -> list[dict]:
    """Future tracked tennis matches used to plan scheduler wake-up times."""
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    matches = await fetch_tennis_day(session)
    upcoming = []
    for match in matches:
        start = _match_dt_bot_tz(match.get("start_time"))
        if start and start.astimezone(timezone.utc) >= now:
            upcoming.append(match)
    return upcoming


async def fetch_tennis_live(session: aiohttp.ClientSession) -> list[dict]:
    """Tracked tennis matches currently live."""
    matches = await _get_cached_tennis_scoreboard(session)
    return [m for m in matches if m.get("status", {}).get("short") == "LIVE"]


async def fetch_tennis_finished_today(session: aiohttp.ClientSession) -> list[dict]:
    """Tracked tennis matches that reached final status today."""
    matches = await _get_cached_tennis_scoreboard(session)
    return [
        m for m in matches
        if m.get("status", {}).get("short") == "FT"
        and _is_today(m.get("start_time"))
        and tennis_final_data_ready(m)
    ]


def _match_dt_bot_tz(start_time: str | None):
    if not start_time:
        return None
    try:
        return to_bot_tz(start_time)
    except Exception:
        return None


def _normalize_name(value: str | None) -> str:
    return " ".join((value or "").strip().lower().split())


def _tennis_identity_key(match: dict) -> str:
    players = sorted([
        _normalize_name(match.get("player_a")),
        _normalize_name(match.get("player_b")),
    ])
    event_name = _normalize_name(match.get("event_name"))
    start_time = match.get("start_time") or ""
    date_part = ""
    if start_time:
        try:
            date_part = to_bot_tz(start_time).date().isoformat()
        except Exception:
            date_part = str(start_time)[:10]
    return f"{players[0]}|{players[1]}|{date_part}|{event_name}"


def _is_today(start_time: str | None) -> bool:
    dt = _match_dt_bot_tz(start_time)
    return bool(dt and dt.date() == bot_now().date())


def _is_future(start_time: str | None, horizon_days: int = TENNIS_UPCOMING_DAYS) -> bool:
    dt = _match_dt_bot_tz(start_time)
    if not dt:
        return False
    now = bot_now()
    return now < dt <= now + timedelta(days=horizon_days)


async def fetch_tennis_upcoming(session: aiohttp.ClientSession, horizon_days: int = TENNIS_UPCOMING_DAYS) -> list[dict]:
    """Tracked tennis matches upcoming within horizon_days."""
    matches = await _get_cached_tennis_scoreboard(session)
    return [m for m in matches if _is_future(m.get("start_time"), horizon_days)]
