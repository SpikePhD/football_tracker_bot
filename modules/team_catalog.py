"""Read-only dashboard choices from cached, provider-identified football data."""

from modules import storage


def teams_from_memory(memory: dict) -> list[dict]:
    """Keep provider namespaces separate; equal display names never prove identity."""
    teams = {}

    def add(name, team_id, provider):
        field = {"espn": "espn_id", "api_football": "api_football_id"}.get(provider)
        raw_id = str(team_id or "")
        if not field or not raw_id.isascii() or not raw_id.isdigit() or int(raw_id) <= 0 or not name:
            return
        identity = str(int(raw_id))
        teams[(provider, identity)] = {
            "name": str(name), "espn_id": None, "api_football_id": None,
            field: identity,
        }

    # Older match/team records have ambiguous ID provenance; do not guess.
    for match in (memory.get("matches") or {}).values():
        for side in ("home", "away"):
            team = match.get(side) or {}
            add(team.get("name"), team.get("id"), match.get("provider"))
    for team_id, team in (memory.get("teams") or {}).items():
        add(team.get("name"), team_id, team.get("identity_provider"))
    # Standings are always fetched from ESPN, including existing cached data.
    for league in (memory.get("leagues") or {}).values():
        for team in league.get("standings", []):
            add(team.get("name"), team.get("team_id"), "espn")
    return sorted(teams.values(), key=lambda team: (team["name"].casefold(), team["espn_id"] or "", team["api_football_id"] or ""))


def cached_team_choices() -> list[dict]:
    return teams_from_memory(storage.load("football_memory.json", {}))
